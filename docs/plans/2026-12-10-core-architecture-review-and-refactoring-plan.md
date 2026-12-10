# OURO 底层核心架构系统性审查与重构总方案（定稿 v2）

- **审查基线**：`HEAD = f7361e8`（`v0.4.12`），定稿日期：2026-12-10
- **参考基准**：[AGENTS.md](../../AGENTS.md)、[架构总览](../architecture/README.md)、[代码组织](../architecture/code-organization.md)、[桌面 Host 计划](desktop-host.md)、[依赖测试](../../tests/architecture/test_boundaries.py)
- **状态**：架构共识已定稿，作为 Stage 0–4 分阶段实施的权威蓝图（本阶段未修改任何源码）。

---

## 0. 已拍板的核心架构决策（Design Decisions Lock）

以下决策已与项目负责人最终确认，后续所有阶段严格遵循，不再反复：

| 决策域 | 最终拍板结论 | 核心架构意义 |
|---|---|---|
| **向后兼容策略** | 项目处于个人内部开发期，**不背历史版本包袱**；允许直接重构内部包结构、领域模型、SQLite schema 与插件 SDK，本地开发数据直接重建，一切向最优设计看齐 | 消除 `sdk.plugins.v8` 兼容层、`RuntimeService` 兼容空壳、schema v1–v6 迁移包袱，可一步到位达到最简一致架构 |
| **存储后端策略** | `sessions` 与 `automation` 统一收敛为**单一规范化 SQLite 存储引擎**（保留 `resources/` 本地文件与导入导出），**彻底移除 `files` 混合后端**；通过清晰窄端口封装，保留未来替换存储实现的解耦边界 | 消除 3,225 行双后端重复代码与 17 次/百提交双写税；SQLite 单写者性能与事务一致性大幅提升 |
| **多窗口实时流式与桌面端底座** | 采用 **「纯进程内单核 `OuroEngine` + 极薄 `Local Engine Server`（本机 loopback HTTP/JSON + SSE）」**：多窗口与未来桌面端共享同一活跃 Engine，通过内存 `EventBus` + `ActiveStreamBuffer` 实现 0ms 丝滑流式恢复 | 连根拔除 `sqlite_drafts` 逐分片写库、跨进程 `FactCursor` 双轨追赶（~2,200+ 行）、多窗口重复拉起 MCP/插件/调度器以及跨进程锁博弈 |
| **插件扩展体系** | 保留**强大代码扩展能力**（进程内 Python 代码插件 + MCP 标准跨进程工具）；**18 条平行通道收敛为 3 个正交原语（Capabilities / Hooks+SessionMode / EngineExtensions）**；坚决删除插件间 RPC 服务网格、插件自注册定时任务、独立动态工具组租约引擎、3,228 行旧 Worker RPC 桥接；内置插件（`goal` / `plan` / `agent_context`）保留全部功能与 harness 设计，按新 3 原语 SDK 同步简化重构 | 插件体系从 ~20,700 行瘦身至 ~4,000–5,000 行（净减 ~75%），核心极轻、SDK 稳定易懂，且扩展表达力不降反升 |
| **Host 演进边界** | 客户端 Host（`tui/` 31.9K LOC 与未来桌面端）**单独规划演进**；本轮聚焦底层核心重构，CLI/TUI 仅做薄适配完成联调与验收 | 聚焦核心降熵，避免 UI 重写与内核重构双线震荡 |

---

## 1. 总体判断

### 1.1 当前架构的宏观量化画像

对 `ouro/` 源码、依赖图、类结构及近 150 次非合并提交（其中 136 次触及 `ouro/*.py`）进行静态与演进分析：

| 指标维度 | 当前实测值 | 架构健康度判断 |
|---|---|---|
| 生产代码规模（`ouro/`） | **629 文件 / 134,185 LOC**（非 TUI 核心约 **102,257 LOC**） | 对本地优先个人智能体显著过重；`application` 占 34,014 行（25.3%），`tui` 占 31,928 行（23.8%），插件相关合计 **~20,700 行（15.4%）** |
| 测试代码规模（`tests/`） | **521 文件 / 166,501 LOC** | 源码 + 测试合计约 30 万行，维护惯性极大 |
| 单次提交爆炸半径（近 150 提交） | **中位数 10 文件 / P90 34 文件 / 最大 181 文件** | **46%** 提交修改 >10 个源码文件，**26%** 修改 >20 个文件 |
| 顶层上帝类（God Class） | `OuroTuiApp`（5,930 行 / 221 方法 / 84 导入）、`AgentService`（2,475 行 / 85 方法）、`RuntimeService`（2,345 行 / 88 方法 / 35 构造参数 / 79 导入）、`TuiController`（2,232 行 / 176 方法 / 51 导入）、`PluginRuntimeResource`（2,143 行 / 66 方法 / 55 导入）、`RuntimeSupervisor`（1,618 行 / 54 方法） | 高频共变高度集中在少数巨型类中 |
| `application/` 内部循环依赖 | **12 组子包双向循环依赖** | 顶层 `OURO_IMPORT_ALLOWLIST` 掩盖了应用层内部严重的网状耦合 |
| 领域层结构（`core/`） | **79 个扁平文件 / 12,019 LOC**（26 个 ≤60 行，最碎仅 3 行）；`SessionRecord` 38 字段、`QueuedInput` 33 字段、`RunRecord` 29 字段、`SessionRepository` 56 方法 | 物理过度碎片化与逻辑聚合体膨胀并存，内层渗入插件宿主概念 |
| 高频共变热对（近 150 提交） | `tui/app.py <-> tui/controller.py`（21 次）、`files/store.py <-> sqlite/store.py`（17 次）、`runtime/service.py <-> plugins/lifecycle/runtime.py`（13 次） | 直接指向三大税源：Host 镜像耦合、双存储后端重复税、运行时与插件宿主强绑定 |

### 1.2 复杂度膨胀的六大根因（第一性原理诊断）

2026-11-27 至 2026-12-09 间的十余轮重构未能从根本上降熵，核心原因在于大多停留在“把巨类方法移到相邻文件并用回调闭包缝合”，未触动以下六大结构性根因：

1. **伪拆分的上帝中枢与回调意面**：`RuntimeService` 虽拆出十余个协作者，仍由其 35 参数构造器全部实例化并注入 20+ 私有闭包，再通过 `_resources[run_id]` 全局字典互相反查，衍生出 `application/` 内部 **12 组循环依赖**；`LocalApplication.from_runtime` 通过构造后二次 `bind_*()` 回绑勉强打通依赖环。
2. **“多租户分布式微内核”式插件过度工程化**：核心代理循环 `InnerAgentLoop` 仅 **34 行**，外围却堆叠了 18 种扩展机制、插件间 RPC 服务网格、插件定时任务、动态工具组租约引擎、3,228 行自研双向 Worker JSON-RPC 桥接和 63 类 SDK，新增一种普通钩子要改 13–14 个文件，`v0.4.x` 时 SDK 已跳升至 `v8`。
3. **双 SQLite 后端的“伪抽象税”与 56 方法超级仓储**：`files` 后端（1,253 行）底层**已完整依赖 14+ 表 SQLite**（外加 JSONL 偏移索引和提交日志），同时并存 `sqlite` 后端（1,585 行），且把全部 56 个查询/写入方法堆在单一 `SessionRepository` 上，造成 17 次/百提交共变与行为分歧。
4. **多进程各自跑完整 Runtime + SQLite 模拟消息队列**：为支持多窗口打开同一会话，多个窗口各自启动完整 Runtime / MCP / 插件 / 调度器，再用 `sqlite_drafts` 逐分片写库 + `FactCursor` 游标对齐（2,532 行）在进程间同步流式输出，导致写放大与观察状态机高度复杂。
5. **领域原语膨胀与 5 层 DTO 镜像**：把 UI 展示、执行指针、子智能体拓扑、插件控制、压缩选择全塞进 38 字段 `SessionRecord` 并整块存成 JSON `payload TEXT`；同一概念在 `core` / `contracts` / `tui/view_models` / `sdk` / `worker/codec` 中被复制 5 遍。
6. **边界治理不彻底**：白名单放行 `application` 依赖 14 个顶层包、`tui` 依赖 13 个、`cli` 依赖 14 个，且未约束子包无环；信任边界内层层重复校验 `history_epoch`、`control_revision`、`execution_contract_hash`、`generation_id` 等防御字段。

---

## 2. 设计缺陷审查

### 2.1 必须修复的架构缺陷（D1–D10）

| 编号 | 维度 | 缺陷名称 | 表现与实证 | 根因 | 影响范围 | 优先级 |
|---|---|---|---|---|---|---|
| **D1** | 核心架构 / 依赖 | `RuntimeService` 上帝中枢与构造后循环回绑 | `runtime/service.py` 2,345 行 / 88 方法 / 35 参数 / 79 导入（45 次变更）；`local_application.py` 存在前向闭包与 `bind_extensions`/`bind_model_generation`/`bind_task_service` 回绑 | 拆分协作者时未建立单向 DAG 组合根与窄用例门面 | 全运行态特性与启动/关闭顺序 | **P0** |
| **D2** | 模块边界 / 依赖 | `application/` 内部 12 组子包双向循环 | `runs`/`runtime`/`inputs`/`sessions`/`agents`/`tool_calls`/`session_controls`/`observations`/`resources` 形成 12 组互引 | 缺乏应用层内部分层 DAG 约束；按技术动词切包导致模型互借 | 应用层 34,014 行全量代码 | **P0** |
| **D3** | 持久化 / 端口 | 56 方法 `SessionRepository` + 双 SQLite 后端冗余 | `files`（1,253 行，底层已是 SQLite）与 `sqlite`（1,585 行）共变 17 次；`SessionCommit` 15 字段大补丁；`automation` 同有双后端 | 历史 JSONL 演进未收口；所有读优化直接塞入单一仓储接口 | `sessions/` 7.9K + `automation/` 0.9K + 测试 11K | **P0** |
| **D4** | 并发 / 多窗口 | 多进程全量 Runtime + SQLite 逐分片草稿同步 | `observations` + `sqlite_drafts` + `FactCursor` 合计 2,532 行；流式输出逐块 `INSERT ... SELECT MAX()+1` 写库；多窗口重复启 MCP/插件 | 缺少进程级单核引擎边界，被迫拿数据库当实时流总线 | 观察层、流式热路径、未来桌面端底座 | **P0** |
| **D5** | 插件系统 | 18 种平行通道 + 重型平台机制导致插件宿主膨胀 | 插件相关 20,700+ 行；`plugins/lifecycle/runtime.py` 2,143 行；新增普通钩子改 13–14 文件；SDK 已升至 `v8` | 把每个钩子做成独立顶层注册表/字段/桥接；引入服务网格/插件定时/旧 Worker RPC | 插件宿主、SDK、内置插件与核心接线 | **P1** |
| **D6** | 领域内核 | `core/` 79 文件扁平碎片化 + 聚合体过胖 + 插件内渗 | 26 文件 ≤60 行；`SessionRecord` 38 字段、`QueuedInput` 33 字段、`RunRecord` 29 字段；含 `PluginClass`/`generation_id`/`execution_contract_hash` | 缺乏按领域聚合的内核边界；顺手下沉公共类型与字段叠加 | 全库最高扇入层，波及全部模块 | **P1** |
| **D7** | 执行管线 | 执行主链被回调闭包与 `_resources[run_id]` 割裂 | 一次 Run 在 7 个对象间通过闭包和 `run_id` 字典往返；聊天与手动压缩各自拼装系统前缀 | 缺少沿调用栈传递的作用域值对象 `RunAttempt` / `TurnContext` | 启动、请求、工具、压缩、续跑全部管线 | **P1** |
| **D8** | 编排职责 | `AgentService` 与 `RuntimeSupervisor` 职责混杂 | `AgentService` 2,475 行 / 85 方法；`RuntimeSupervisor` 1,618 行 / 54 方法，混杂调度、事件订阅、活动投影与资源管理 | 调度、观察投影与委派业务未正交拆分 | 多智能体演进与 Host 观察接入 | **P1** |
| **D9** | 过度工程 / 防御 | 5 层 DTO 镜像 + 信任边界内重复防御校验 | `core -> contracts -> view_models -> sdk -> worker/codec` 重复搬运；内置插件走全套 SemVer/包校验；JSON Blob 整块覆盖 | 迭代期习惯叠加防呆层而不做架构减法 | 推高 30%–40% 冗余代码量与维护成本 | **P1** |
| **D10** | Host 边界（后续专项） | `OuroTuiApp`（5,930 行）与 `TuiController`（2,232 行）单体失控与越层导入 | TUI 直接导入 `core` 92 次、`config`/`local_*`/`sdk`/`tools` 等 13 个包 | Host 缺乏独立状态层，业务编排渗入 UI | TUI 可维护性与桌面端复用（本轮做薄适配，Host 专项单独治理） | **P2** |

### 2.2 应保留的核心能力与必要复杂度（K1–K4）

| 编号 | 保留项 | 保留理由（对应真实产品约束） | 处理方式 |
|---|---|---|---|
| **K1** | 工具停驻（审批/问答/子任务等待）与崩溃冷恢复语义、`start`/`outcome` 分离、使用前权限复查、`primary_tool_wait` | 本地工具具有不可逆外部副作用，崩溃或等待恢复必须准确判断副作用状态与当前授权 | 完整保留业务语义，简化持久化表结构与统一归属裁决入口 |
| **K2** | 三大内置 Provider 线协议（`openai_responses` / `openai_chat_completions` / `anthropic_messages`）与 `auth/` 独立边界 | 独立外部协议变化源，现有边界清晰且测试完备 | 原样保留，仅微调使其依赖新的 `kernel/ports/provider.py` |
| **K3** | `InnerAgentLoop`（34 行）与可插拔 `RunDriver` 原语 | 极简且高表达力，是支持自定义高级 Agent 循环的黄金抽象 | 保留并提升为内核一级原语 |
| **K4** | `goal`、`plan`、`agent_context` 内置插件的完整产品功能与 Harness 设计、MCP 工具集成、Skills 发现与附件资源管理 | OURO 核心个人智能体体验与扩展范式验证 | 功能 100% 保留，按新 3 原语 SDK 与精简核心端口重构实现 |

---

## 3. 重构原则与架构红线

以 [AGENTS.md](../../AGENTS.md) 为基准，确立以下不可逾越的工程铁律：

1. **先做减法，严禁防御性堆叠**：新抽象必须证明“简化了谁的调用、隔离了哪种真实变化”。不引入 DI 框架、不为单一稳定实现造空壳接口、不造通用管线解释器、信任边界内不重复校验哈希/修订号。
2. **显式作用域传递，消灭全局表与闭包网**：单次执行的锁、取消信号、能力快照通过 `async with RunAttempt(...)` 作用域承载并沿调用栈单向传入，禁止 `dict[run_id, ...]` 反查与服务间互塞私有回调。
3. **内核零污染、依赖严格指向内层**：`kernel/` 零外层依赖，禁止任何插件宿主内部细节、存储实现或 UI 概念渗入；输出端口由内层/应用侧按需定义，适配器向外实现。
4. **应用层严格无环 DAG**：`app/` 子包间强制 0 循环依赖，单向分层推进；组合根 `bootstrap.py` 必须单向构造完成，**0 处构造后 `bind_*()` 回绑**。
5. **单一事实源，拒绝无意义 DTO 镜像**：应用层直接返回不可变 `kernel` 领域值对象或极简查询投影，仅在跨进程 HTTP/SSE 边界与独立 `sdk` 边界做显式序列化映射。
6. **单文件与接口尺寸红线**：核心服务文件原则上 **≤600–800 行**，构造参数 **≤6–8 个**，单个存储端口 **≤12 个方法**。

---

## 4. 目标架构方案（定稿蓝图）

### 4.1 宏观架构全景与运行拓扑

```mermaid
flowchart TB
    subgraph Hosts["输入适配器 (Hosts — 独立演进)"]
        CLI["cli (离线命令直调 Engine / 交互命令连 Server)"]
        TUI["tui (薄适配连接 EngineClient)"]
        Desktop["未来 Desktop Host (Tauri / WebView / Qt)"]
    end

    subgraph LocalServer["极薄本地服务层 (ouro/server/ ~450-600 LOC)"]
        HTTP["Loopback HTTP/JSON + SSE Server\n(127.0.0.1:ephemeral + 随机 Token + engine.json 探活)"]
        Client["EngineClient (统一本地/远程透明调用面)"]
    end

    subgraph Engine["OuroEngine — 纯进程内单核 (零网络依赖，可独立嵌入式运行与单测)"]
        Bootstrap["bootstrap.py (唯一单向 DAG 组合根 + 优雅停机)"]

        subgraph App["应用编排层 (ouro/app/ — 严格无环 DAG)"]
            direction TB
            subgraph L3["L3 上层业务域"]
                Agents["agents (委派 / 预算 / Agent树 / 恢复)"]
                Tasks["tasks (定时任务领取与调度)"]
                Settings["settings (配置 / 认证 / Skills / 导出导入)"]
                PluginApp["plugins (插件安装 / 启停 / 配置 / 命令派发)"]
            end
            subgraph L2["L2 核心执行域"]
                Execution["execution (RunEngine / RunAttempt / TurnPipeline / ToolBatch / Scheduler)"]
                Context["context (统一前缀构建 / 上下文准备 / 压缩策略)"]
                Sessions["sessions (会话管理 / 历史编辑撤销 / 输入受理队列)"]
            end
            subgraph L1["L1 基础支撑域"]
                Events["events (内存 EventBus + ActiveStreamBuffer)"]
                ExtFacade["extensions (CapabilitySnapshot / HookRunner / SessionMode 仲裁)"]
            end
        end

        subgraph Kernel["纯领域内核 (ouro/kernel/ — 零外部依赖，~15 模块)"]
            KModels["session / run / message / tool / context / driver / delegation / task / events / errors"]
            KPorts["ports/ (5 个窄存储端口 + ProviderPort + ExtensionHostPort)"]
        end

        subgraph Adapters["输出适配器 (ouro/adapters/)"]
            SQLite["storage/sqlite (单一规范化 SQLite 引擎 + resources 本地文件)"]
            Providers["providers (OpenAI Responses / Chat / Anthropic + auth)"]
            PluginHost["plugins (InProcess Loader / ExtensionHost / 3 原语装配)"]
            ToolsMCP["tools & mcp & skills (内置工具 / MCP / 技能发现)"]
            LocalIO["local (原子文件 I/O / 进程树 / 凭据存储)"]
        end
    end

    SDK["ouro/sdk/ (独立精简 3 原语 SDK ~250-350 LOC，零依赖 ouro 内核)"]
    Builtins["ouro/builtin_plugins/ (goal / plan / agent_context — 吃自己的狗粮)"]

    CLI --> Client
    TUI --> Client
    Desktop --> Client
    Client -->|"多窗口 / 桌面端"| HTTP
    Client -->|"离线短命令 / 单测直连"| Bootstrap
    HTTP --> Bootstrap

    Bootstrap --> App
    Bootstrap --> Adapters

    Agents --> Execution
    Agents --> Sessions
    Tasks --> Execution
    PluginApp --> ExtFacade
    Execution --> Context
    Execution --> Sessions
    Execution --> ExtFacade
    Execution --> Events
    Context --> ExtFacade
    Sessions --> Events

    App --> Kernel
    Adapters --> Kernel
    PluginHost --> SDK
    Builtins --> SDK
```

---

### 4.2 六大核心设计原语与精确接口契约

#### 原语 1：正交分解的 `Session` 与 `Run`（`ouro/kernel/session.py`, `run.py`）

- **`Session` 不再是 38 字段大杂烩**，逻辑上分解为 4 个清晰值对象：
  - `SessionMeta`：`session_id`, `kind("primary"|"subagent")`, `root_session_id`, `parent_session_id`, `delegation_id`, `workspace`, `model_route`, `reasoning`, `approval_mode`, `interaction_mode`, `created_at`
  - `SessionState`：`status("idle"|"running"|"suspended"|"failed")`, `active_run_id`, `history_epoch`, `last_message_id`, `active_compaction_id`, `updated_at`
  - `SessionUiMeta`：`title`, `title_source`, `pinned`, `archived`, `tags`（纯 UI 字段，变更不碰执行态）
  - `SessionModeState`：`modes: tuple[ActiveMode, ...]`（`mode_id`, `owner_plugin_id`, `activation_id`, `exclusive_domain`, `state: JsonDict`），取代重型 `HarnessVersion` + `SessionControlActivation` 全套复杂嵌套。
- **`Run` 收敛为 5 个清晰主状态**：
  - `RunStatus = Literal["queued", "running", "suspended", "completed", "terminated"]`
  - 挂起态显式携带 `suspend_reason: Literal["approval", "user_input", "child_wait"] | None`
  - 终结态显式携带 `termination_reason: Literal["aborted", "failed", "paused"] | None`
  - **进程内瞬态执行段 `RunAttempt`**：通过 `async with execution.open_attempt(session_id, run_id) as attempt:` 获取内存执行锁、`AbortSignal`、`CapabilitySnapshot` 租约与 `ActiveStreamBuffer` 句柄，退出 `async with` 自动按序清理，**彻底消灭 `dict[run_id, RunResources]` 全局表**。

#### 原语 2：线性 `TurnPipeline`（`ouro/app/execution/pipeline.py`）

默认 `InnerAgentLoop`（34 行）不变，驱动清晰的 4 步管道（全部显式接收 `attempt: RunAttempt`，零闭包反查）：
1. **`prepare_turn(attempt, request_spec) -> PreparedRequest`**：
   - 调用统一纯函数 `build_session_prefix(session, snapshot, skills, agent_prompt)`（**常规聊天与手动压缩 100% 复用**）；
   - 执行 `before_model_request` Hooks 注入动态系统提示与上下文片段（如 `agent_context`、`plan`、`goal`）；
   - 按原子消息帧、活跃压缩点与媒体预算投影最终消息序列。
2. **`invoke_model(attempt, prepared) -> ModelTurnResult`**：
   - 调用绑定 Provider 流式输出；
   - 每个增量分片同步写入 `attempt.stream_buffer` 并广播到内存 `EventBus`（**零 SQLite 写入**）；
   - 响应完成或异常中断时，一次性原子落盘助手消息/请求头/用量并清空当前流缓冲。
3. **`execute_tool_batch(attempt, batch_calls) -> BatchOutcome`**：
   - 统一承接模型工具调用与 Driver 程序化工具调用；
   - 顺序执行：`before_tool_call` Hooks → 权限裁决（含工具级/插件级覆盖与子智能体工具上限）→ 并发/独占批调度 → 遇到审批/问答/子任务等待则原子提交挂起检查点并返回 `suspended` → 全部完成后按源顺序原子提交结果与 `after_tool_call` 状态变更。
4. **`settle_run(attempt, outcome)`**：
   - 校验预算与 `on_turn_complete` / `on_run_finished` Hooks（如 Goal 续跑决策）；
   - 原子落盘终态，退出 `RunAttempt` 释放锁与租约，最后通知 `SessionScheduler` 推进队列中下一项输入。

#### 原语 3：5 个解耦的窄存储端口（`ouro/kernel/ports/storage.py`）

彻底取代 56 方法 `SessionRepository` 与 15 字段万能 `SessionCommit`，所有端口均可被任何未来存储后端独立实现：

```python
class SessionLedgerPort(Protocol):
    """写侧：语义明确的原子业务提交，每项操作保证单事务一致性。"""
    def create_session(self, meta: SessionMeta, ui: SessionUiMeta, initial_input: QueuedInput | None = None) -> SessionSnapshot: ...
    def update_session_meta(self, session_id: str, patch: SessionMetaPatch) -> SessionMeta: ...
    def update_ui_meta(self, session_id: str, patch: SessionUiMetaPatch) -> SessionUiMeta: ...
    def enqueue_input(self, session_id: str, item: QueuedInput, *, coalesce_key: str | None = None) -> InputReceipt: ...
    def cancel_queued_input(self, session_id: str, input_id: str) -> bool: ...
    def start_run(self, session_id: str, run: RunRecord, *, consumed_input_ids: tuple[str, ...], messages: tuple[MessageRecord, ...]) -> RunRecord: ...
    def commit_turn_step(self, session_id: str, run: RunRecord, *, messages: tuple[MessageRecord, ...], request_header: ModelRequestHeader | None = None, mode_updates: tuple[ModeMutation, ...] = ()) -> None: ...
    def commit_tool_batch(self, session_id: str, run: RunRecord, *, calls: tuple[ToolCallRecord, ...], outcomes: tuple[ToolOutcomeRecord, ...], messages: tuple[MessageRecord, ...] = (), mode_updates: tuple[ModeMutation, ...] = ()) -> None: ...
    def finish_run(self, session_id: str, run: RunRecord, *, messages: tuple[MessageRecord, ...] = (), mode_updates: tuple[ModeMutation, ...] = (), next_input: QueuedInput | None = None) -> None: ...
    def commit_compaction(self, session_id: str, compaction: CompactionRecord) -> None: ...
    def truncate_history(self, session_id: str, *, before_message_id: str, expected_last_id: str) -> TruncationResult: ...
    def commit_mode_change(self, session_id: str, mutations: tuple[ModeMutation, ...], *, expected_epoch: int) -> SessionModeState: ...

class SessionQueryPort(Protocol):
    """读侧：轻量分页与快照查询，绝不触发写操作或扫描自愈。"""
    def list_sessions(self, query: SessionListQuery) -> list[SessionSummary]: ...
    def get_session(self, session_id: str) -> SessionDetail: ...
    def list_messages(self, session_id: str, *, before_seq: int | None = None, limit: int = 100) -> MessagePage: ...
    def list_queued_inputs(self, session_id: str) -> list[QueuedInput]: ...
    def get_run(self, session_id: str, run_id: str) -> RunRecord: ...
    def get_active_tool_batch(self, session_id: str, run_id: str) -> ToolBatchView | None: ...
    def get_latest_request(self, session_id: str) -> LatestRequestView | None: ...
    def list_compactions(self, session_id: str) -> list[CompactionRecord]: ...
    def export_session_bundle(self, session_id: str) -> SessionBundle: ...
    def import_session_bundle(self, bundle: SessionBundle) -> SessionMeta: ...

class DelegationStorePort(Protocol):
    """子智能体委派专用持久化端口。"""
    def create_delegation(self, record: DelegationRecord) -> DelegationRecord: ...
    def get_delegation(self, delegation_id: str) -> DelegationRecord: ...
    def list_delegations(self, root_session_id: str, *, parent_run_id: str | None = None) -> list[DelegationRecord]: ...
    def find_by_idempotency(self, root_session_id: str, key: str) -> DelegationRecord | None: ...
    def update_delegation(self, record: DelegationRecord, *, expected_rev: int) -> DelegationRecord: ...

class TaskStorePort(Protocol):
    """定时自动化任务存储端口（收敛单 SQLite 实现）。"""
    def create_task(self, task: TaskRecord) -> TaskRecord: ...
    def get_task(self, task_id: str) -> TaskRecord: ...
    def list_tasks(self) -> list[TaskRecord]: ...
    def save_task(self, task: TaskRecord) -> TaskRecord: ...
    def delete_task(self, task_id: str) -> None: ...
    def record_execution(self, execution: TaskExecution) -> None: ...
    def list_executions(self, task_id: str, *, limit: int = 50) -> list[TaskExecution]: ...

class UsageLedgerPort(Protocol):
    """模型用量与费用审计端口。"""
    def record_usage(self, entry: UsageEntry) -> None: ...
    def query_run_usage(self, run_id: str) -> UsageSummary: ...
    def query_session_tree_usage(self, root_session_id: str) -> UsageSummary: ...
    def query_period_usage(self, query: UsageQuery) -> UsageReport: ...
```

---

#### 原语 4：单一规范化 SQLite 表结构草图（`ouro/adapters/storage/sqlite/schema.sql`）

单一数据库文件 `~/.ouro/ouro.db`（WAL 模式 + `PRAGMA foreign_keys = ON` + `synchronous = NORMAL` / 关键写按需 `FULL`），大文件附件与图片仍独立存于 `~/.ouro/resources/`（按内容摘要命名），彻底取代每会话独立 `session-data.sqlite3` + JSONL 偏移索引 + `journal.py` + 双任务文件存储：

```sql
-- 1. 会话主表（结构化高频列 + 清晰索引，告别 38 字段整块 JSON）
CREATE TABLE sessions (
    session_id          TEXT PRIMARY KEY,
    kind                TEXT NOT NULL CHECK (kind IN ('primary', 'subagent')),
    root_session_id     TEXT NOT NULL,
    parent_session_id   TEXT,
    delegation_id       TEXT,
    workspace           TEXT,
    model_route         TEXT,
    reasoning_json      TEXT NOT NULL,
    approval_mode       TEXT NOT NULL DEFAULT 'inherit',
    interaction_mode    TEXT NOT NULL DEFAULT 'interactive',
    status              TEXT NOT NULL DEFAULT 'idle',
    active_run_id       TEXT,
    history_epoch       INTEGER NOT NULL DEFAULT 0,
    active_compaction_id TEXT,
    title               TEXT NOT NULL,
    title_source        TEXT NOT NULL DEFAULT 'fallback',
    pinned              INTEGER NOT NULL DEFAULT 0,
    archived            INTEGER NOT NULL DEFAULT 0,
    tags_json           TEXT NOT NULL DEFAULT '[]',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    last_activity_at    TEXT NOT NULL
);
CREATE INDEX idx_sessions_list ON sessions(archived, pinned DESC, last_activity_at DESC);
CREATE INDEX idx_sessions_root ON sessions(root_session_id);

-- 2. 会话扩展模式表（Goal / Plan / 自定义模式独立存储，按 mode_id 原子更新）
CREATE TABLE session_modes (
    session_id          TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    mode_id             TEXT NOT NULL,
    activation_id       TEXT NOT NULL,
    owner_plugin_id     TEXT NOT NULL,
    exclusive_domain    TEXT,
    state_json          TEXT NOT NULL DEFAULT '{}',
    activated_at        TEXT NOT NULL,
    PRIMARY KEY (session_id, mode_id)
);

-- 3. 顺序消息表（原生 INTEGER seq，无需 JSONL 字节偏移表）
CREATE TABLE messages (
    session_id          TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    seq                 INTEGER NOT NULL,
    message_id          TEXT NOT NULL UNIQUE,
    run_id              TEXT,
    turn_id             TEXT,
    role                TEXT NOT NULL,
    kind                TEXT NOT NULL,       -- user | assistant | tool_result | harness | context
    content_json        TEXT NOT NULL,
    reasoning_text      TEXT,
    continuation_json   TEXT,                -- Provider 续接 artifact
    meta_json           TEXT NOT NULL DEFAULT '{}',
    created_at          TEXT NOT NULL,
    PRIMARY KEY (session_id, seq)
);
CREATE INDEX idx_messages_run ON messages(session_id, run_id, seq);

-- 4. 执行记录表（5 个清晰主状态 + 显式原因 + 检查点）
CREATE TABLE runs (
    run_id              TEXT PRIMARY KEY,
    session_id          TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    history_epoch       INTEGER NOT NULL,
    kind                TEXT NOT NULL,       -- agent | compaction
    origin              TEXT NOT NULL,       -- user | follow_up | plugin | delegation | task
    driver_id           TEXT NOT NULL,
    status              TEXT NOT NULL,       -- queued | running | suspended | completed | terminated
    suspend_reason      TEXT,
    termination_reason  TEXT,
    abort_requested     INTEGER NOT NULL DEFAULT 0,
    budget_json         TEXT,
    checkpoint_json     TEXT,                -- Driver 停驻恢复检查点
    error_text          TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX idx_runs_session ON runs(session_id, created_at DESC);

-- 5. 待处理输入队列
CREATE TABLE queued_inputs (
    input_id            TEXT PRIMARY KEY,
    session_id          TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    seq                 INTEGER NOT NULL,
    mode                TEXT NOT NULL,       -- follow_up | steer
    source              TEXT NOT NULL,       -- user | plugin | delegation | task
    owner_activation_id TEXT,
    coalesce_key        TEXT,
    status              TEXT NOT NULL,       -- pending | consumed | cancelled
    payload_json        TEXT NOT NULL,
    consumed_by_run_id  TEXT,
    created_at          TEXT NOT NULL
);
CREATE INDEX idx_inputs_pending ON queued_inputs(session_id, status, seq);

-- 6. 工具调用与结果事实（保留 start/outcome 分离以保障崩溃冷恢复）
CREATE TABLE tool_calls (
    session_id          TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    run_id              TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    batch_id            TEXT NOT NULL,
    tool_call_id        TEXT NOT NULL,
    seq                 INTEGER NOT NULL,
    tool_name           TEXT NOT NULL,
    arguments_json      TEXT NOT NULL,
    status              TEXT NOT NULL,       -- ready | running | waiting_approval | waiting_user | waiting_child | completed | failed | aborted
    attempt             INTEGER NOT NULL DEFAULT 0,
    interaction_json    TEXT,                -- 审批/问答/模式归属
    started_at          TEXT,
    outcome_json        TEXT,                -- 确定性执行结果
    PRIMARY KEY (session_id, run_id, batch_id, tool_call_id)
);

-- 7. 上下文压缩、最近请求快照、资源引用、子智能体委派、定时任务、用量账本
-- compactions / request_snapshots / session_resources / delegations / tasks / task_executions / usage_entries
-- （均在同一 SQLite 库内按规范化列建模，删除 response_drafts 与 locations/journal 等历史冗余表）
```

---

#### 原语 5：3 原语插件系统与精简 `ouro.sdk`（`ouro/sdk/plugins/` + `ouro/adapters/plugins/`）

**内核端口仅 2 个简洁协议（`ouro/kernel/ports/extensions.py`）**：

```python
HookPoint = Literal[
    "on_input",              # 输入受理前拦截/改写（原 prompt_policies）
    "before_model_request",  # 组装系统提示与动态上下文（原 system_prompt + context_providers）
    "before_tool_call",      # 工具执行前门控/改写/拒绝（原 tool_policies）
    "after_tool_call",       # 工具完成后置观察与模式状态更新
    "on_turn_complete",      # 助手输出无工具时裁决是否允许结束（原 turn_policies）
    "on_run_finished",       # Run 终态续跑决策（原 continuation_policies）
    "on_event",              # 异步只读事件观察（原 observers）
]

class CapabilitySnapshot(Protocol):
    """一次决策的不可变只读快照；随 RunAttempt 作用域自动释放。"""
    @property
    def tools(self) -> ToolCatalog: ...                         # 已冻结不可变工具集合（内置+MCP+插件）
    @property
    def commands(self) -> Mapping[str, CommandSpec]: ...
    @property
    def skills(self) -> tuple[SkillPackage, ...]: ...
    def hooks_for(self, point: HookPoint, *, active_modes: frozenset[str]) -> tuple[HookRegistration, ...]: ...
    def get_driver(self, driver_id: str) -> RunDriver: ...
    def get_provider(self, protocol: str) -> ModelProviderFactory: ...
    def get_compaction(self, strategy_id: str) -> CompactionStrategy: ...
    def get_mode(self, mode_id: str) -> SessionModeSpec | None: ...
    def close(self) -> None: ...

class ExtensionHostPort(Protocol):
    def snapshot(self) -> CapabilitySnapshot: ...
    async def start(self) -> None: ...
    async def close(self) -> None: ...
```

**内置 3 大插件映射到新 3 原语 SDK（验证极简表达力与完整 Harness 保留）**：

| 内置插件 | 旧架构用到的重型机制 | 新 3 原语实现（100% 保留功能与 Harness 设计） | 预期精简 |
|---|---|---|---|
| **`agent_context`** | `manifest v3` + `system_prompt_providers` ×2 | 注册 1 个 `Hook(point="before_model_request", priority=9000)`，返回分层 `AGENTS.md` 指令与运行时事实 | ~150 行 → ~90 行 |
| **`plan`** | `tools` ×2 + `commands` + `session_controllers` + `context_providers` + `tool_policies` | 注册 `SessionMode("plan", exclusive="primary_behavior")` + 2 个 Tools（`EnterPlanMode` / `ExitPlanMode`）+ 1 个 `/plan` Command + 2 个绑定 `when_mode="plan"` 的 Hooks（`before_model_request` 注入计划状态、`before_tool_call` 执行只读门控） | ~700 行 → ~350 行 |
| **`goal`** | `tools` ×3 + `commands` + `session_controllers` + `continuation_policies` + `context_providers` + 复杂释放回执 | 注册 `SessionMode("goal", exclusive="primary_behavior")` + 3 个 Tools（`GetGoal` / `CreateGoal` / `UpdateGoal`）+ 1 个 `/goal` Command + 2 个绑定 `when_mode="goal"` 的 Hooks（`before_model_request` 注入目标与进度、`on_run_finished` 决定自动续跑或收口） | ~1,434 行 → ~700 行 |

**插件宿主内部仅 3 个清晰模块**（彻底拆解 2,143 行的 `PluginRuntimeResource`）：
1. `adapters/plugins/store.py`：包安装、校验、配置 schema 与启停状态持久（静态，无运行态）。
2. `adapters/plugins/loader.py`：`PluginLoader` 策略接口 + 默认 `InProcessPythonLoader`（加载私有模块、构造极简 `PluginContext`、拿到 `PluginRegistration`；未来若真需隔离进程，只需新增 `SubprocessLoader` 实现同一接口）。
3. `adapters/plugins/host.py`：`ExtensionHost`（维护唯一当前不可变 `CapabilitySnapshot`、收到 `invalidate_tools()` 或插件启停时构建新快照原子替换、管理 `BackgroundService` 启停与引用计数排空）。

---

#### 原语 6：极薄 `Local Engine Server` 协议与生命周期（`ouro/server/`，~450–600 行）

- **进程发现与防僵死锁文件 `~/.ouro/engine.json`**（文件权限 `0600`）：
  ```json
  { "pid": 12345, "host": "127.0.0.1", "port": 54321, "token": "<32B-random-hex>", "started_at": "..." }
  ```
  - 客户端连接流程：读 `engine.json` → 100ms 超时 `GET /health`（校验 token）→ 存活即直连；不存在或探活失败则原子抢锁并拉起后台子进程 `ouro _engine --home <path>`，等待就绪后直连。
- **自动优雅退出**：Engine 追踪当前活跃 SSE 连接数 + 运行中 Run 数 + 活跃定时任务；当“连接数 = 0 且无活跃 Run”持续满空闲窗口（默认 30s，可配置常驻）自动优雅关闭 MCP、插件与 SQLite 并清理 `engine.json`。
- **极简 HTTP/JSON + SSE 端点（直接映射 `OuroEngine` 用例，零业务规则复制）**：
  - `GET /health`：健康与版本探活
  - `GET /v1/sessions`、`POST /v1/sessions`、`GET /v1/sessions/{id}`、`GET /v1/sessions/{id}/messages`
  - `POST /v1/sessions/{id}/inputs`（受理输入并调度执行）、`POST /v1/sessions/{id}/runs/{run_id}/abort`
  - `POST /v1/sessions/{id}/interactions/{call_id}/resolve`（审批 / 问答提交）
  - `GET /v1/sessions/{id}/stream`（**SSE 实时流**：连接瞬间先推送“当前会话头 + 内存 `ActiveStreamBuffer` 正在生成的文本/推理缓冲 + 当前活跃工具批次状态”，随后 0ms 零延迟续推 `EventBus` 实时增量；慢客户端背压只丢弃或合并该连接自身的 UI 展示帧，绝不阻塞 Engine！）
  - `GET /v1/agents/...`、`GET /v1/tasks/...`、`GET /v1/settings/...`、`GET /v1/plugins/...`

---

### 4.3 目标目录结构与严格 DAG 依赖规则

```text
ouro/
├── kernel/                          # 纯领域内核（零外层依赖，~15 文件，~4K LOC）
│   ├── session.py                   # SessionMeta / SessionState / SessionUiMeta / SessionModeState
│   ├── run.py                       # RunRecord / RunStatus / RunBudget / 状态迁移纯函数
│   ├── message.py                   # MessageRecord / ContentBlock / AtomicFrame
│   ├── tool.py                      # 不可变 ToolDefinition / ToolCall / ToolResult / Permission / Batch 投影
│   ├── context.py                   # PreparedRequest / ContextBuilder / CompactionRecord
│   ├── driver.py                    # InnerAgentLoop (34行) / RunDriver / DriverCheckpoint
│   ├── delegation.py                # DelegationRecord / AgentDefinition / Budget 规则
│   ├── task.py                      # TaskRecord / TaskExecution / Cron 规则
│   ├── events.py                    # 统一领域事件类型
│   ├── errors.py                    # 领域异常体系
│   └── ports/
│       ├── storage.py               # 5 个窄持久化端口
│       ├── provider.py              # ModelProvider / StreamChunk / Usage
│       └── extensions.py            # CapabilitySnapshot / HookPoint / ExtensionHostPort
│
├── app/                             # 应用编排层（严格无环 L1 -> L2 -> L3，~12-14K LOC）
│   ├── events/                      # L1: EventBus / ActiveStreamBuffer / 活动状态投影
│   ├── extensions/                  # L1: HookRunner / SessionMode仲裁（不依赖插件加载实现）
│   ├── sessions/                    # L2: SessionService / InputQueue / HistoryEditor
│   ├── context/                     # L2: PrefixBuilder（聊天与摘要共用）/ ContextService / CompactionService
│   ├── execution/                   # L2: RunEngine / RunAttempt / TurnPipeline / ToolBatchExecutor / SessionScheduler
│   ├── agents/                      # L3: DelegationService / AgentBudget / AgentTreeQuery / Recovery
│   ├── tasks/                       # L3: TaskService / TaskScheduler
│   ├── settings/                    # L3: ConfigService / ProviderAuthService / SkillService / TransferService
│   ├── plugins/                     # L3: PluginManagementService / CommandDispatcher
│   └── engine.py                    # OuroEngine 薄聚合门面（仅组合各域服务与启停，无业务逻辑）
│
├── adapters/                        # 输出适配器（向内实现 kernel/ports）
│   ├── storage/sqlite/              # 单一规范化 SQLite 适配器（实现全部 5 个存储端口）
│   ├── providers/                   # 保留现有 openai_responses / openai_chat / anthropic_messages / auth
│   ├── tools/                       # 内置工具 + MCP 桥接 + Skills 目录发现
│   ├── plugins/                     # PluginStore / InProcessPythonLoader / ExtensionHost
│   └── local/                       # 原子 I/O / 进程树 / 资源文件库 / 凭据文件库
│
├── server/                          # 极薄 Local Engine Server (HTTP+SSE) & EngineClient (~500 LOC)
├── sdk/plugins/                     # 独立精简 3 原语 SDK (~250-350 LOC，零依赖 ouro.*)
├── builtin_plugins/                 # goal / plan / agent_context（按新 SDK 精简重构）
├── cli/                             # CLI Host（薄适配 EngineClient）
├── tui/                             # TUI Host（本轮薄适配，后续独立专项瘦身）
└── bootstrap.py                     # 唯一组合根：严格单向 DAG 装配，0 处构造后 bind_*()
```

**自动化架构门禁（固化至 `tests/architecture/test_boundaries.py`）**：
1. `ouro/kernel/**` 禁止导入任何 `ouro.*` 非 `kernel` 模块，禁止出现 `plugin_id`/`generation_id` 等插件宿主实现概念。
2. `ouro/sdk/**` 禁止导入任何 `ouro.*` 模块。
3. `ouro/app/**` **强制 0 组子包循环依赖**，且严格遵守 `L3 -> L2 -> L1 -> kernel` 单向边；禁止导入 `ouro.adapters.*`、`ouro.server.*`、`ouro.cli.*`、`ouro.tui.*`。
4. `ouro/adapters/**` 之间禁止横向互引，仅依赖 `kernel`（以及 `adapters/plugins` 依赖 `sdk`）。
5. `ouro/server/**` 仅依赖 `app/engine.py`、`kernel`、`bootstrap.py`，严禁包含业务规则。

---

## 5. 五阶段迁移与演进路线（Stage 0 → Stage 4）

鉴于无历史兼容包袱且客户端 Host 独立改进，路线收紧为 **5 个干脆利落、每阶段独立验收且可单阶段回滚的里程碑**：

### Stage 0：规格护栏、性能基线与架构门禁（3–5 天）
- **目标**：在动第一行架构代码前锁定“功能不漂移、性能不降级、依赖不倒退”的自动化裁判。
- **核心动作**：
  1. 盘点并标记核心端到端黑盒行为回归集（基本对话、流式输出、工具并发/独占执行、审批/问答停驻与冷恢复、撤销截断、上下文自动/手动压缩、Goal 续跑、Plan 只读门控、子智能体同步/异步委派与预算、定时任务、数据导出导入）。
  2. 建立 `tests/benchmarks/` 基准测试套件：测量空会话启动、Mock 模型+工具 10 轮吞吐、1,000 条消息分页加载、插件快照构建耗时。
  3. 编写新一代架构门禁测试框架（检查 `kernel/` 零外依、`app/` 子包 0 循环、`adapters/` 隔离、单文件与端口尺寸告警）。
- **退出标准**：基准数据记录归档，现有测试全绿。

### Stage 1：重建纯领域内核 `kernel/` 与单一规范化 SQLite 存储引擎（1.5–2 周）
- **目标**：夯实最底层基石，彻底终结 79 扁平文件与双 SQLite 后端冗余（解决 D3、D6）。
- **核心动作**：
  1. 按 4.2 节新建 `ouro/kernel/`（~15 个高内聚模块）与 5 个窄存储端口（`SessionLedgerPort`、`SessionQueryPort`、`DelegationStorePort`、`TaskStorePort`、`UsageLedgerPort`）。
  2. 实现全新的单一规范化 `ouro/adapters/storage/sqlite/` 适配器（覆盖规范化表结构、原子写命令、分页读、资源文件引用与 `export/import` 归档）。
  3. 为 `kernel` 纯状态转换与 `sqlite` 适配器编写高覆盖率独立单元测试（含并发事务、崩溃冷恢复、历史截断、模式 CAS、委派幂等）。
- **退出标准**：`kernel/` 与新存储层全部单测通过，读写延迟显著优于旧双后端基线；暂未破坏旧运行路径，随时可独立回滚。

### Stage 2：重写线性核心执行管线与内存实时流总线（2 周）
- **目标**：彻底取代 `RuntimeService`（2,345 行）、12 组应用循环、`_resources[run_id]` 全局表与双轨 SQLite 观察（解决 D1、D2、D4 核心、D7）。
- **核心动作**：
  1. 实现 L1 `app/events/`（进程内 `EventBus` + 内存 `ActiveStreamBuffer` + 轻量活动投影）与 `app/extensions/`（`HookRunner` + `SessionMode` 统一仲裁提交）。
  2. 实现 L2 `app/sessions/`（会话 CRUD、输入排队、历史截断）、`app/context/`（统一 `build_session_prefix` 供聊天与手动压缩共用）、`app/execution/`（`RunAttempt` 作用域、`TurnPipeline`、`ToolBatchExecutor`、纯队列版 `SessionScheduler`）。
  3. 对接现有 `providers/`、`auth/`、`tools/`、`mcp/`、`skills/` 适配器（轻量微调导入路径至 `kernel/ports/`）。
  4. 编写无插件/内存替身状态下的全量执行编排测试（覆盖流式中断、审批/问答停驻与冷恢复、手动/自动压缩前缀一致性、取消与并发队列）。
- **退出标准**：`app/` L1+L2 子包循环依赖为 **0**，单向 DAG 构造验证通过，核心执行黑盒测试 100% 通过。

### Stage 3：重写 3 原语插件宿主、精简 SDK、内置插件与上层业务域（2 周）
- **目标**：将插件体系从 20.7K 行瘦身至 ~4–5K 行，同步拆轻 `AgentService` 与 `Tasks`（解决 D5、D8、D9）。
- **核心动作**：
  1. 设计并实现全新的精简 `ouro/sdk/plugins/`（3 原语：Capabilities / Hooks+SessionMode / EngineExtensions，~250–350 LOC，零 `ouro.*` 依赖）。
  2. 实现 `ouro/adapters/plugins/`（`store.py` / `loader.py` / `host.py`），支持进程内 Python 代码插件、动态 `invalidate_tools()` 快照刷新、自定义 Provider / RunDriver / CompactionStrategy / BackgroundService；移除服务网格、插件定时任务、旧工具组租约与旧 Worker RPC。
  3. 同步重构 3 个内置插件（`goal`、`plan`、`agent_context`）与代表性 `examples/plugins/`（验证工具、配置、自定义 Driver、自定义 Provider、Skill、动态工具等全能力覆盖）。
  4. 按 L3 无环边界重构 `app/agents/`（拆为 Delegation / Budget / TreeQuery / Recovery，代码量从 2,475 行压至 ~800 行）、`app/tasks/`（纯调度 Agent 会话，切断与插件的循环）与 `app/settings/`。
  5. 编写全新唯一组合根 `ouro/bootstrap.py`（严格单向 DAG，0 处 `bind_*()`）。
- **退出标准**：内置插件（Goal/Plan/AgentContext）全套功能与 Harness 回归测试 100% 通过；子智能体委派、预算、交互路由与定时任务全绿；插件宿主代码量达标。

### Stage 4：接入极薄 `Local Engine Server`、CLI/TUI 薄适配联调与旧代码清退（1.5–2 周）
- **目标**：打通多窗口 0ms 实时流式体验，完成全链路切换并彻底删除所有遗留旧模块（解决 D4 闭环、D9、D10 铺垫）。
- **核心动作**：
  1. 实现 `ouro/server/`（~450–600 行 loopback HTTP/JSON + SSE 服务端、`~/.ouro/engine.json` 探活与自动拉起/空闲退出、`EngineClient`）。
  2. 完成 CLI 与 TUI 的薄适配接入（CLI 离线命令直调 `OuroEngine`，交互式 TUI/CLI 通过 `EngineClient` 连接共享 Engine；TUI 自身内部重构留待后续独立 Host 专项）。
  3. 执行**多窗口端到端专项验收**：窗口 A 发起长流式生成与工具调用 → 窗口 B 中途打开同一会话验证 0ms 瞬时恢复流式输出 → 窗口 B 执行审批/取消 → 窗口 A 实时同步且状态一致 → 关闭窗口 A 后台 Run 不中断 → 全部关闭后 Engine 空闲自动退出。
  4. **彻底删除全部退场旧代码**：旧 `ouro/core/` 冗余文件、旧 `ouro/application/` 巨类与回调网、旧 `sessions/backends/files/`、`automation/local_files.py`、旧 `plugins/` 18 通道与 Worker RPC、`sdk/plugins/v8.py` 及 `worker_*.py`、`sqlite_drafts.py`、`local_application.py` 旧装配代码。
  5. 跑通 Stage 0 建立的全量基准测试对比与架构门禁测试，更新 `docs/architecture/` 与实装代码 100% 对齐。
- **退出标准**：旧代码清零、所有架构 KPI 与性能基线达标、全量测试 + `mypy` + `ruff` 通过。

---

## 6. 设计哲学与核心约束校验

| 核心约束 | 本方案（v2 定稿）的满足方式与验证保障 |
|---|---|
| **1. 本地优先的个人智能体** | 单一本地 SQLite（`~/.ouro/ouro.db`）+ 本地 `resources/` 文件；`Local Engine Server` 仅监听 `127.0.0.1` + 本地随机 Token + 首窗自启/无窗自退，零外部服务依赖、零运维负担。 |
| **2. 灵活、稳定、强大的插件系统** | 完整保留进程内任意 Python 代码执行能力、Tools（含动态刷新）、Commands、Skills、MCP、7 个生命周期 Hooks + `SessionMode`、自定义 Provider / RunDriver / Compaction / BackgroundService；3 原语收口后契约极其稳定，告别 v0.4 即 v8 的频繁破坏。 |
| **3. 轻量、高效、边界清晰分层合理** | 核心非 UI 代码预计从 **~102K LOC 缩减至 ~45K–52K LOC（净瘦身 ~50%）**；`kernel -> app (0 循环 DAG) -> adapters -> server -> hosts` 边界由自动化 AST 测试刚性守护。 |
| **4. 长期可演进与高可维护性** | 5 个窄存储端口随时可换底层存储；`PluginLoader` 策略接口随时可扩展新加载方式；HTTP+SSE `Local Engine Server` 直接成为未来桌面端 Host 的标准底座；变更爆炸半径从 10 文件压降至 ≤3–4 文件。 |
| **5. 直观、易懂的人类可理解原语** | 全系统仅需理解 **6 个核心原语**（正交 `Session` / 5 态 `Run`+`RunAttempt` / 4 步 `TurnPipeline` / 3 原语插件 / 5 窄存储端口 / 单核 `OuroEngine`+薄 `Server`），读完 30 分钟即可掌控整个核心。 |
| **6. 已有功能与性能不漂移、不降级** | **功能零漂移**：Stage 0 锁定全部核心产品规格黑盒回归集（含 Goal/Plan/AgentContext/子智能体/停驻冷恢复/MCP/Skills/多窗口流式），逐阶段全绿验收。<br>**性能净提升**：① 彻底消除逐分片写 `response_drafts` SQLite 表，流式热路径写库次数从 ~100 次/Turn 降至 **1 次/Turn**；② 取消 JSONL + SQLite 双写与多进程 WAL 锁争用；③ 工具定义注册即冻结，消除目录重投影重复深拷贝与校验；④ 多窗口共享单一 MCP/插件实例，内存与进程开销随窗口数降为 $O(1)$；Stage 0 基准测试门禁兜底。 |
| **7. 严禁过重工程与防御性设计** | 坚决删掉插件间 RPC 服务网格、插件定时任务、独立工具组租约引擎、3,228 行旧 Worker RPC、双 SQLite 后端、跨进程草稿追赶双轨状态机、5 层镜像 DTO 与构造后 `bind_*` 回绑；零 DI 框架、零兼容空壳。 |

---

## 7. 可衡量的架构验收标准（KPI）

| 验收维度 | 重构前基线（`v0.4.12`） | 重构后硬性验收标准 | 验证手段 |
|---|---|---|---|
| **核心非 UI 代码总量** | ~102,257 LOC（512 文件） | **≤55,000 LOC**（净缩减 ≥45%） | 静态行数统计脚本 |
| **插件体系代码总量** | ~20,700 LOC（含内置插件） | **≤6,500 LOC**（宿主+SDK ≤5,000，内置插件 ≤1,500） | 静态行数统计脚本 |
| **`app/` 内部循环依赖** | **12 组**双向循环 | **0 组** | `tests/architecture/` AST 门禁 |
| **组合根构造形态** | 4+ 处构造后 `bind_*()` 与前向闭包 | **0 处构造后回绑**，纯单向 DAG | 代码审查 + 独立构造测试 |
| **核心单文件与构造复杂度** | `RuntimeService` 2,345 行 / 35 参数；`AgentService` 2,475 行；`PluginRuntimeResource` 2,143 行 | 核心服务单文件 **≤800 行**，构造参数 **≤8 个** | 静态 AST 复杂度门禁 |
| **存储后端与端口规模** | 2 套 SQLite-based 会话后端 + 2 套任务后端 + 56 方法仓储 | **1 套规范化 SQLite 引擎**；每个存储端口 **≤12 方法** | 端口 AST 检查 + 替换实现验证 |
| **插件新增 Hook 扩散度** | 新增 1 种普通回调改 **13–14 文件** | 新增 1 个 Hook 点改动 **≤3 文件** | 实测演练验收 |
| **多窗口流式同步体验** | 依赖逐块写 SQLite + `FactCursor` 轮询 | 内存 `ActiveStreamBuffer` + SSE **0ms 续流**，流式期间 **0 次草稿写库** | 多客户端集成压测 + SQLite 写计数断言 |
| **典型功能变更爆炸半径** | 中位 10 文件 / P90 34 文件 | 常规特性/管线调整 **中位 ≤4 文件，P90 ≤10 文件** | 重构后增量改动实测 |
| **质量与性能门禁** | `v0.4.12` 全量测试与 Stage 0 基准 | 核心功能规格 100% 通过、`mypy`/`ruff` 零告警、覆盖率 ≥80%、热路径 P95/P99 **优于或持平基线** | `pytest` + `benchmarks` + CI 门禁 |

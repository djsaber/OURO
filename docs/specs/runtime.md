# 核心运行时规格

## 目标与范围

核心运行时负责把一次用户输入转换为可恢复的 Run，并在模型响应、工具调用、人工交互和终止状态之间
维护一致的状态机。核心状态机不直接访问 CLI、文件系统或具体 Provider 实现。

## 领域对象

Session、Run、Message 等可独立持久化的核心记录继承同一版本化记录契约。新记录默认写入当前版本，
但持久化读取必须经过 versioned decoder 并要求 payload 显式包含当前 `schema_version`；普通 Pydantic 字段默认值
不能作为旧数据迁移。OURO 模型忽略未声明字段，但仍严格校验已声明字段、必填字段和领域约束；未知字段不会进入
规范对象或再次持久化。嵌套值对象随其根记录版本演进，只有独立写入的 artifact 才建立独立解码边界。

### Session

Session 是长期会话容器。关键字段包括：

- `session_id`：稳定身份；
- `current_model`：会话选择的完整 `provider_id/endpoint_id` 路由，`null` 表示未指定；底层 `model_id` 由端点配置确定；
- `status`：`idle`、`running`、`waiting_user`、`waiting_approval` 或 `failed`；
- `active_run_id`：唯一 active Run；
- `last_message_id`、`message_count`：canonical message 游标；
- `context_selection`：当前摘要身份及媒体选择边界；
- `harness_version`：当前不可变业务状态版本；`history_epoch`：当前执行历史代次；
- lineage、标题、归档、置顶、工作区与标签状态。

同一 Session 同时最多存在一个 active Run。

首次直接用户输入通过校验与 Prompt Policy 后，Session、持久输入及原生 Session commit 回执在同一发布边界成立，
随后通过正常队列消费边界启动 Run。Host 可用 `new_session_id` 指定新会话身份；该身份已有准备资源时原位接续其归属，文件身份和路径不变。
没有准备资源的输入无需预留文件空间。`input_id` 标识一次 Host 提交，`SessionService.input_accepted` 按该身份定位 Input 接受事实，
同一进程把首条输入从受理直接移交给执行时，共用当次策略决定与目录租约。重开宿主后，待消费输入沿用原 Run 身份与 Driver，按当前扩展目录重新评估策略。拒绝时输入保留在队列中，模型尚未派发。
已有会话按 FIFO 推进。以输入身份重试时，终态结果取自该输入规范消息所属的 Run。占用中的会话仍可返回当前活动 Run。
草稿保存、恢复及资源保留策略由 Host 决定。

Session 可保存一个尚未消费的 `continuation_request`，记录命令提交身份、历史代次和控制修订。
它是执行意图，不是模型输入或 Harness 业务状态。对话执行启动与凭据消费共同提交；停止命令、控制修订变化和
历史撤销使旧凭据失效。重放提交结果不能重复执行，维护 Run 不消费对话续跑凭据。

### Run

Run 表示一次可恢复执行。状态集合为：

`queued`、`running`、`waiting_user`、`waiting_approval`、`waiting_child`、`completed`、`aborted`、`failed`、
`paused`、`recoverable`。

运行阶段为：`model_streaming`、`tool_preflight`、`human_interaction`、`tool_execution`、
`subagent_join`、`result_commit`。Run 保存模型摘要、活动工具批次、待审批身份、终止请求和错误信息。
完成、失败或暂停的提交同时记录这次 Driver 调用是否返回文本、是否遇到工具错误。摘要归属于这次终态的结束时间。可续跑的失败或暂停还记录当时的会话事实修订，以便在同一 Run 的下一次执行中辨认新发布的工具结果。
按回执读取结果时，正文来自该 Run 保留的助手消息，错误码来自 Run，用量来自账本。既有 Run 可按保留的助手消息和已发布的工具事实查询。[用量规格](usage-and-billing.md#run-消耗与宿主边界)
ProviderStreamEvent 的 error 可附带供应商无关 error_code；原生模型请求将其传给 Driver 执行边界，
写入 run_failed.payload.error_code 并进入 RunResult/CLI JSON 的 error_code。Core 不解释认证状态或 HTTP 对象，
不在 RunRecord 复制认证状态；请求侧分类见[请求认证规格](request-authentication.md)。

Run 的 `current_request_id` 与最近准备输入同提交；可能开始调用与计数随后同提交。具体边界见
[会话持久化](session-persistence.md#canonical-数据与投影)。

活动 Run 可在 model turn 边界切换路由，因此不能仅凭 `RunRecord.model` 重建逐轮模型历史；每次实际 Provider
请求使用的 provider、endpoint 与 model 以 `model_request_started` 事件和 usage 记录为权威。

用户输入受理按 `input_id` 返回持久回执。创建会话时，首个输入与会话一同发布。已有会话上的直接执行在取得执行锁并重读后，一次提交输入事实、消费状态、消息与 Run。调度器消费已受理单元时沿用队列身份、Driver 和来源；执行已预留的 Run 时核对预留身份和所属会话。忙会话保留输入的 `steer` 或 `follow_up` 模式。

### Run Driver 与原生端口

Driver 执行用例复用进程内的上下文准备、请求提交、用量结算和事件记录服务。每次调用持有自己的模型请求执行器、取消信号、恢复位置和流开始通知。每轮根据所属 Run 重新选择可用工具与有效预算。

`RunRecord` 保存不可变的 `driver` 绑定。默认算法的身份为
`ouro.default`；插件 Driver 保存 `plugin_id/run_drivers/id`、以及所属插件和传递依赖的实现引用。
每个实现引用包含 plugin identity/class、release、配置修订 ID 和执行契约哈希，不保存解析后的凭据。
Host 在执行前校验精确契约，缺失或不匹配时报告错误，不切换算法。Driver 调用只租用所属插件及其依赖，
模型轮次的工具与上下文目录仍在原生边界刷新。

当前目录不包含所需契约时，Host 从已安装的不可变包和配置修订按需构建所需 generation，校验完整契约后开放调用。
该装载不修改插件选版、不发布全局贡献、不启动后台服务。并发调用可复用仍持有租约的相同实现；进入等待或结束后
释放租约并关闭不再使用的 generation。已禁用的插件或依赖不参与恢复；禁用沿实际 generation 依赖关系撤销在途调用。
Builtin 必须匹配当前应用提供的发布契约。装载使用当前插件私有数据，不复制或回滚数据格式。

`RuntimeService.run(driver_id=...)`、Host 输入和 SDK `SessionInput(driver_id=...)` 在接受 follow-up 输入时
选择算法，完整实现契约随排队输入保存；消费时据此创建 Run。升级不改变已接受输入的 Driver 或依赖，排队引用也
参与包保留检查。`steer` 不能选择 Driver。原子输入 batch 必须选择同一 Driver，`all_at_once` 不合并不同契约。
Host 输入的相同 queue ID 重试复用已接受回执，不重新选版；已有 Run 的 Driver 不能由后续输入改变。
自定义 Driver 使用原生模型请求、工具批次、输入交付和 Agent 控制端口，计数、用量、上下文、工具权限和审批由 Host 执行。
模型请求执行原生模型预算；Agent 控制保留共享预算与 Delegation 约束。
Driver 的完成意图由 Host 写入终态；默认算法的 turn policy 不自动作用于自定义算法。

Driver 不持有或累计 canonical 消息列表。模型请求只传执行身份与本次指令，准备服务读取当前选择；
输入和工具操作的消息位置由 Session 提交分配，不由 Driver 的列表长度决定。turn policy 反馈提交后只返回续跑决定。
assistant 重试按 Run/turn 点查已提交回包。Runtime 执行快照只含 Session、当前待处理 Run 与 active/last 执行头；
续跑按成员查询确认保留输入，已消费 Host 输入按身份定位，插件批次按消费状态确认。
审批、回答和委派恢复按身份读取目标 Run。单会话冷恢复从运行快照识别当前历史代次的待结算 continuation，结算成功后重读快照。显式全局维护按会话查询待处理 Run。
显式对话续跑候选通过执行头和待处理 Run 查询定位；Agent 预算读取原始账本汇总和窄 Run 计数，
不扫描历史 Run 正文。当前 Run 的观察快照由 Call、Draft 和请求头构造，具体契约见
[会话观察](session-observation.md)和[用量与计费](usage-and-billing.md)。
默认算法和插件算法均以 `RunDriverHandler` 调用同一 `NativeRunDriverContext`。默认算法在模型轮次和工具批次
后检查插入输入，并在无工具响应后评估 turn policy；完成策略由 `NativeRunTurns` 接入。

`steer` 由 Host 的原生输入边界交付给当前 Run。每次模型决策前，Host 消费待交付输入并将消息纳入该次上下文。
SDK `context.inputs.consume()` 允许算法显式声明一个安全决策边界，返回已提交的 `RunInput` 视图；
算法可以在模型、工具或普通插件服务之间读取输入，不要求实现默认循环。显式消费后紧接的模型请求不再消费额外单元；
后续模型或工具操作结算后重新开放隐式边界。再次显式调用表示算法主动开始另一个决策边界。
交付遵循 `one_by_one`／`all_at_once` 和原子 batch 的队列规则，保留 Prompt Policy、来源、媒体及资源引用，
不消费 `follow_up`。返回视图与 Host 记录分离，修改视图不改写历史。输入读取只加载 Session 队列元数据，不重复读取完整历史。

模型提出工具后，Driver 可以先读取 steering，再决定是否执行提议。转向新的模型请求、程序化工具调用或自己的最终答复时，
Host 关闭原请求，在历史中用 `model-tools-skipped` 标明哪些工具未执行。原句柄随之失效。
原生工具已开始执行或正在等待审批时，steering 保留在持久队列，待结果提交后交付给同一 Run。取消或策略拒绝不提前移除未交付输入。
自定义算法负责决定何时完成；没有进一步安全决策边界的剩余输入依照排队输入终结规则处理，Host 不擅自重跑算法。

`DriverFinished(text, response_id=...)` 可以选定当前已保存的无工具模型响应作为最终答复。Host 校验句柄和文本，
保留原消息的推理、路由、时间和 Provider continuation，不重复写入 assistant 消息。省略句柄时，文本作为 Driver
自己的最终输出保存。后续模型请求或程序化工具调用使先前的最终响应句柄失效。

工具批次、调用与 canonical 结果记录 `producer`。模型批次绑定真实 assistant 消息；程序化批次记录 Driver 身份，
不创建 assistant tool call、不增加模型计数。两种来源共用原生 preflight、权限、审批、执行和恢复链路。
Provider 边界将程序化结果呈现为带 `driver-tool-result` 标签的 `harness` 通知。标签属性 `tool_name`、`tool_call_id`
和 `is_error` 标明调用及错误状态。正文按协议能力呈现工具内容和媒体。程序化结果可独立参与上下文与压缩。

Agent 端口将类型化的 spawn、send、interrupt 请求交给原生工具边界，复用 Agent catalog、Delegation、子 Session
和同步等待。批次遵循 Host 工具并发配置，子任务遵循原生调度并发限制。重启后加载会话会恢复其有限 Agent 聚合，
已完成的子任务结果继续结算原父 Run，不重新创建子任务。

可等待的工具调用携带最多 64 KiB UTF-8 JSON checkpoint。checkpoint 与具体原生批次绑定，并在批次开始前
通过同一个 Session commit 持久化，工具副作用不能先于它发生。状态为：

- `pending`：原生工具批次尚未结算，包含审批、用户输入和子任务等待；
- `ready`：原生结果已提交，完成的批次保留在 Run 上供 Driver 恢复；
- `consumed`：Host 已原子标记消费并移除活动批次，允许把 checkpoint 与工具结果交给 Driver 一次。

结果沿用原生工具事实。原生工具帧、Call 发布状态与 checkpoint 在同一次 Session 提交中生效。
默认 Driver 当场继续时，发布直接将 checkpoint 记为 `consumed`。插件结果交付和暂停后的恢复先记为 `ready`，
由取回结果的 Driver 消费。开始发布的在线进度通知无需单独保存批次。
发布前中断时，恢复协调器使用原 Call/Outcome 完成整帧；发布已决定后按原生决定收尾，不补写逐条结果回执。
媒体、资源引用与执行时间从固定 Outcome 读取，不重新执行工具。执行中断且没有可靠结果时记录未知反馈，
不推断外部副作用已经撤销；该历史反馈不因迟到结果而改变。
进入等待后 Driver 返回 `DriverSuspended`，结束调用并释放执行所有权；恢复先结算原生批次，再校验原 Driver、
消费 checkpoint 并调用其恢复入口。消费前中断可以继续交付已结算结果；消费后中断不能从插件函数开头自动重跑。
没有可恢复 checkpoint 的自定义 Run 不支持任意位置重放。默认算法也使用原生批次 checkpoint；其逻辑只通过
原生执行端口产生事实，因此可以在 checkpoint 已消费后的中断中，从已结算历史继续模型轮次，不重放已执行工具。

原生端口只在所属 Driver 调用期间有效，同一 Run 的调用按顺序等待。Host 在结算 Driver 前取消并等待未完成的
原生调用，避免调用越过 Run 终态。插件撤销和 Run 中断均传播到模型流、工具及 worker 的父子调用。
用户中断时，原生端口先取消所属工作并完成结果结算，Driver 外层再取消剩余算法代码；工具取消回执与批次终态
先于 Run 的中断终态发布。

默认和插件 Driver 均建立所属 Run 的原生调用作用域。新的子 Run 使用自己的 Session、Run 及工作区事实，不继承
已结束父回调的身份。普通插件服务可通过 `PluginContext.models/tools/agents` 复用调用链上的原生端口；服务不另建
Run 或预算。嵌套调用继承只读约束，需要声明 `sessions.write`，且不能在另一原生操作内部重入当前 Run。
调用结束后旧上下文失效，不能借另一个 Run 的活跃回调重新使用它。worker 的原生路由沿 Host 保存的父请求上下文
解析目标；peer 提供的 Run ID 不构成授权。服务业务 RPC 跟随调用生命周期，模型和工具继续使用原生预算与取消。

### Run/Session 状态转移

Run 是执行状态的唯一权威，Session 只保存面向 Host 与查询的粗粒度投影。`plan_run_transition` 是不访问
Store、锁、事件或外部系统的纯规则：它校验 Session/Run identity、限制终态迁移、要求
active Run 没有 `ended_at` 且 terminal Run 必须有 `ended_at`，并在同一个时间点生成 Run 与 Session 写入计划。

Session 投影规则为：

- `queued`、`running`、`waiting_child` -> `running`，保留唯一 `active_run_id`；
- `waiting_user` -> `waiting_user`，`waiting_approval` -> `waiting_approval`；
- agent Run 的 `failed` -> `failed` 并清除 active owner；
- `completed`、`aborted`、`paused`、`recoverable`，以及 compaction Run 的 `failed` -> `idle` 并清除
  active owner。

所有 active 状态之间允许在同一 Run 内 wait/resume；active Run 可以进入 terminal 状态。显式继续可以在同一
history epoch 内将 `aborted`、`failed`、`paused`、`recoverable` Run 重新置为 running，清除结束标记并取得执行所有权；
普通写入和迟到事件不能触发该迁移。completed Run 保持终态；历史撤销后的继续创建新 Run。新 Run 只能从
`queued` 或 `running` 注册。
application 用例负责取得 mutation lock 并准备业务字段。预留与启动、正常完成、失败、暂停、取消请求和取消终态
通过同一 `SessionCommit` 保存 Run 与 Session 投影；完成或失败产生的最终 assistant 消息也在该提交中。
消息头和数量由提交边界从当前 Session 推进，不接受 Driver 的历史列表重算。已提交的模型响应不重复追加。
已终结或正在取消的 Run 不接受新的完成输出。业务状态与事实修订号在同一 Session 提交中保存，
成功后才发送在线通知；恢复只补齐原提交允许的存储效果。
账本记账、continuation、tool batch 审计和消息游标等不改变 Run status 的写入不属于状态迁移。

审批、回答和子任务返回均由 `ParkedRunExecution` 取得原 Run 的执行锁。它在锁内重读当前批次，按交互身份裁决，
在一次会话提交内保存该项决议及 Run 的下一状态，再通知订阅者。审批允许覆盖参数，回答可产生下一次提问。
子任务返回按 Run、批次、Call 和尝试编号取得已经落盘的结果。有就绪项时继续调度，只有外部等待时交权，
整帧反馈发布后才继续原 Driver。原执行者在交互等锁期间退出时，新执行者在锁内依据调用事实恢复该批次，
随后校验并应用原交互。Session 的后续输入在释放执行锁后调度。

运行时识别预留 Run 已写入的目录绑定时，代次集合可以为空。执行时按记录的身份取得所需实现，进程内租约由当前执行者持有。

### Message 与 model turn

- `MessageRole` 包含 `system`、`user`、`assistant`、`tool_result` 和 `harness`。框架通知使用 `harness`，用户原文与工具结果使用各自的原生角色。
- Host 及插件输入、Context Fragment 与续跑决策的默认角色为 `harness`。持久消息保留角色、生产来源和可选的 `semantic_tag` 与 `semantic_attributes`。
- 请求构建时，标签及属性形成一次语义包络。支持 `supports_inline_system_messages` 的端点原位接收 `system`，其他端点原位接收 `user`。基础系统指令通过独立的 system prompt 提供。
- 用户、assistant、Harness 和工具结果消息都可以属于 canonical history。
- assistant 工具请求写入类型化 `tool_calls`。
- 工具消息保存固定 Call/Outcome 引用；执行与查询显式物化类型化 `tool_result`，结果正文由 Outcome 拥有。
- 框架控制反馈与原始观察分开保存，发布后由固定消息拥有；Driver 和模型读取组合后的反馈，控制失败不改写原 Outcome。
- 可展示的模型思考写入类型化 `reasoning_content`。
- 原生协议续接数据写入 `provider_continuation`，并标记来源 provider、protocol 和 model；通用消息帧是跨路由续跑依据。
- 一次模型响应中的 assistant 工具请求及其结果共享 `turn_id`。
- `turn_id` 只能出现在拥有 `run_id` 的消息上。
- 工具身份与思考续接状态不得写入 `metadata`。
- durable input queue 把单条输入或非空有序 `SessionInputBatch` 视为消费单位；逐条消费配置不能拆分 batch，组内
  canonical messages 必须属于同一 Run 或同一安全 turn 边界。

## 运行流程

1. Host 调用 `RuntimeService.run`。
2. 新会话被创建，或现有会话通过运行态快照执行恢复检查；中断 Run 只读取匹配的当前请求头和 Draft，
   将已写前缀固化为 partial；不读取旧模型事件或把工具参数片段当成可执行调用。
3. 取得 session run lock；锁竞争失败时返回 active Run 或明确的 `SessionBusyError`。
4. `RunLifecycle.start` 持久化 active Session/Run。
5. 输入消息按提供方给出的 role、semantic tag 和 provenance 原样持久化并产生事件。
6. `InnerAgentLoop` 通过 `RunModelRequests` 请求模型。宿主复用已加载的 canonical messages 准备上下文，
   检查预算、提交请求计数并调用 request-local `RuntimeAdapter`；正常模型轮次不得重新加载完整 Session 历史。
7. 模型文本和 reasoning 先追加当前 Draft，再通知观察者；工具参数片段只作实时观察。
   `done` 后完整工具调用交给 `ToolCallCoordinator`，正式消息与请求响应关闭和 Draft 清理同提交。
8. waiting 状态通过 approve/reject/AskUser 或 child 结果恢复同一 Run。省略审批 ID 时，命令选定收到时的待审批项。等待执行锁期间，该项已裁决或提问批次已更新时，迟到的决定失败，当前等待保留。
9. Run 退出执行时释放执行许可和环境绑定；终态清理 Observer 隔离状态，已投递的观察任务独立完成收尾。
10. 在 model turn 边界消费 steer 输入；Run 结清并释放 session run lock 后通知会话调度，后续输入按当前队列事实取得执行机会。

`RunResult` 仅包含 Session/Run、最终文本、原始用量摘要、错误码与 `had_tool_error`。它描述本次调用，
不持有整 Run 的 events、tool_results 或 usage IDs，也没有隐式加载这些历史的属性。
Driver 只拥有当前响应/批次及错误标志，已完成批次的正文从执行链释放；需要历史时显式查询消息和 Outcome。
CLI print 使用有界事件订阅呈现实时输出，JSON 返回上述摘要；显式消息查询取得历史成果，不提供历史通知回放。

Run 的启动、恢复、完成、失败、暂停、取消意图及终态由 Run/Session 同一提交保存，提交后在线通知。
输入受理与消费、continuation 结算、controller 释放和 turn-policy 反馈沿用各自事实提交边界；
通知不进入永久存储。取消发生在提交之后时，从已接受的 checkpoint 返回状态，不重新调用策略。
遗漏通知通过统一事实位置补齐，不通过重新执行业务补通知。输入正文由 Input 拥有，失败原因由 Run 保存。

## Run 进程内资源

`RunDriverExecution` 按 run_id 登记 `RunResources`，绑定决策，并按控制器和委派范围选择工具。
`RunResources` 持有该 Run 的目录租约、控制视图、委派上限、Agent 目录和工具协调器，替换绑定时释放前一份租约。
持久事实归属 Session、Run、ToolCall 与 Delegation。执行锁和取消信号归属 `RunExecutionOwnership`。

模型请求在预算判断后取得本次绑定。Driver 直接请求工具时以当前模型轮次绑定一次，模型计量只记录实际请求。
`RunCompletion` 在等待及终态释放资源，用量账本读取失败时也归还租约并传递原错误。执行阶段失败时由取得资源的用例收尾。CLI、TUI 和 Supervisor 复用同一执行边界。

- 每轮模型决策取得当前不可变 Catalog。工具描述、上下文提供方、技能、派遣目录及该响应产生的工具调用共享
  这个绑定；下一轮重新取得当前能力。模型请求已经发出后，不把调用转交同名新实现。未装配插件的 Runtime
  同样按此边界绑定 Host ToolRegistry。
- `waiting_approval`、`waiting_user`、`waiting_child`、暂停和终态释放 Run 的环境租约及协调器。恢复取得当前
  环境，只检查待完成调用的精确契约、当前权限及控制要求。不存在重建整个历史 Catalog 的步骤。
- 队列只保存输入、来源和接受凭据，不持有可执行环境。用户输入入队与消费均执行相应时点的 Prompt Policy；
  拒绝消费保留队列事实，不把旧 allow 当作永久许可。原子输入批次不拆分。
- 插件命令是独立的当前环境操作，即使目标 Session 有等待中的 Run，也使用当前 Catalog；Harness 在命令执行前
  捕获，提交时检查同一版本与历史边界。
- Observer 为已投递工作独立持有租约，回调完成、取消或超时后释放。旧执行实例负责已开始的回调；禁用关闭 gate，
  禁止该实例接受新的回调，已有副作用按正常结束或未知结果处理。
- 所有入口显式登记资源，异常和取消关闭已取得租约。重复释放幂等；Runtime 关闭尝试释放全部资源并汇总错误。

环境变化不影响规范历史的可读性。Run metadata 中 Catalog 与 generation 信息是最近绑定的审计摘要，不能作为
Session 继续的整体前提。持久 ToolInvocation、控制 activation 和 Delegation 分别承担操作、约束和委派契约。

## Inner loop 边界

`InnerAgentLoop` 是默认 `RunDriverHandler`，只拥有“模型 → 工具 → 模型”算法及默认 turn 规则：

- `RunDriverContext.request_model` 返回本次真实模型响应及句柄。
- `RunDriverContext.execute_model_tools` 使用句柄执行原生批次；进入等待时算法返回 `DriverSuspended`。
- `DefaultRunTurns` 提供插入输入消费与完成策略；`NativeRunTurns` 将其连接到原生会话状态。
- `DriverFinished` 表达完成意图，`NativeRunDriverContext` 统一管理完成、失败、暂停、取消和 checkpoint 消费。

`RunModelRequests` 属于 Application，先检查本 Run 与共享预算，再向 Run 执行器取得本次决策的能力。
它负责路由解析、上下文准备、请求计数、用量入账和事件发布。用量以原请求身份写入原生账本，
即使响应不可用或记账期间收到取消，已报告的用量仍属于该 Run。

`execute_model_request` 属于 Core，负责响应流的所有权、增量聚合、完成原因判断、工具参数解析及响应时间记录。
它返回包含部分输出的 `ModelExecutionResult`；不持久化 Session/Run，不选择下一步算法。

模型请求开始时成对采样 UTC 时间与单调时钟；Run 内请求的起点包含请求计数提交及开始事件发布的耗时。
思考结束与请求结束时间均由同一 UTC 起点加单调时钟经过时间生成，不受请求期间系统校时影响。
阶段时间只在首次从思考转入正文或工具调用、以及请求结束时采样；收到 `done`/`error` 时记录请求结束，
未收到终止事件的异常中断、流耗尽与 AbortSignal 在关闭流后计时。未出现正文或工具调用的思考以请求结束为结束点。
`ModelResponseRecord` 保持开始、思考结束、请求结束的顺序校验；单调时钟读数不进入持久化格式。

普通执行和回答恢复共用同一个尝试检查点。Start 提交后取得 attempt 和开始时间，确定结果和取消后的迟到结果按同一调用身份与 attempt 保存。批次串行提交兄弟检查点，发布完整工具帧时保持原请求顺序。

工具等待由 `ToolCallCoordinator` 通过 `RunLifecycle.save_batch_state` 原子提交。返回值使用提交后的记录，
包含已消费的 harness change 和绑定的交互身份；Driver 上下文直接消费已提交的等待结果。
上述请求类型是宿主内部契约。Core 不依赖 SessionStore、CLI、插件 Manifest 或 Provider factory。

## 运行配置边界

`RuntimeSettingsResolver` 负责本地运行设置的读取、校验和文件标识缓存，消费方不访问配置文件。
`RuntimeService.refresh_configuration` 发布完整的有效设置；模型请求通过 `ModelRequestPorts.prepare_configuration`
在预算检查前准备配置，返回本次有效 Run 预算。预算拒绝的请求不绑定能力、不构建上下文。
工具批次、非空队列消费和首次运行绑定各自在自己的消费边界获取设置，复用同一读取与发布机制；
不同操作的生命周期不合并。进行中的压缩保留独立快照，工具执行器在后续使用时按需更新。
刷新机制不主动执行请求、不遍历活动 Run，也不接管插件或连接生命周期。各配置的生效时机见[配置指南](../guides/configuration.md#配置生效边界)。

## Provider 流契约

- `RuntimeAdapter` 以每个 provider stream 一个常驻 reader 和一个固定容量 FIFO 解耦网络生产与 Core 消费。
  reader 是 provider 迭代器的唯一调用者；FIFO 承担输出背压，Host 或 UI 的输出消费等待不直接暂停 socket 读取。
  首个 done 到达后，reader 先调用 Application 提供的计量结算回调，再排队完成事件；该回调不发布内容或推进算法。
  此时 Provider 已结束响应，后续事件不再读取。取消或展示失败可以丢弃排队内容，不能抹去已接收的原始报告。
  账本及 Session 收尾的边界见[用量与计费](usage-and-billing.md#run-消耗与宿主边界)。
- FIFO 保持事件顺序。每个连续语义段中首个 `text_delta` 或 `reasoning_delta` 不等待未来分片；后续快速分片以
  上次同类发射时间为锚点，在最多 8 ms 且不续期的窗口内合并。到达时窗口已截止的慢分片立即交付。合并受
  16 KiB 字符上限约束，不得跨 continuation、tool、retry、done、error、类型切换或携带 usage/completion 的
  事件边界。Provider 原始 chunk 边界不属于 Core 的稳定语义。
- Provider 异常必须在已排队事件之后按序交付，不能转换为正常 `done`。消费者结束、取消或 abort 时必须取消 reader
  并关闭 provider async iterator，不能遗留网络读取任务。
- 模型请求执行器以第一个 `done` 或 `error` 为终止边界，返回前关闭 adapter 及其 provider 流。
  Python task cancellation 在关闭流后向调用方传播；AbortSignal 返回部分输出，宿主结算原生取消状态。
- Provider 在适配器边界将流式和非流式工具调用统一转换为 `tool_call_delta`。流式响应收到分片即交付，
  非流式响应从完整调用中提取同样的身份和参数。
- `tool_call_delta.index` 是当前 assistant 响应内从零开始的工具调用序号，并稳定关联同一调用；Provider
  适配器必须在统一边界内把供应商原生 content-block 坐标归一化，不能向 Core 泄漏。`id_delta`、
  `name_delta` 和 `arguments_delta` 字段均保持追加分片语义。省略 `arguments_delta` 或传入 `None` 表示本片没有参数文本。
  字符串按原样追加，可与身份同片到达。完成时若从未收到参数文本，沿用空对象 `{}`；若收到过文本，则解析拼接结果，
  包括显式空串。空串后续补齐为合法 JSON 对象时，调用有效。
- `RunModelRequests` 按到达顺序发布 `model_tool_call_delta`。Core 执行器按工具 index 追加分片，
  完成时一次拼接参数并校验调用身份。参数 JSON 必须是键唯一、数值有限的对象，同批调用标识必须唯一。
- 完成事件的用量记录先于输出可用性判断。输出长度受限、过滤或不完整时，不执行工具片段，不保留可重放 continuation。
- 正常结束的模型响应可能包含非法参数 JSON、缺失或重复的调用标识、缺失的工具名，或缺少结束原因所声明的调用。
  这些问题产生 `ModelOutputRejected`，携带本次原因和错误码，整批工具均未执行。
  Driver 显式指定本次请求的工具集合时，集合外的提议也按整批拒绝。使用默认目录时，查无此工具或实际参数不符合 schema 均按调用返回工具错误。
- 每次原生模型请求只生成一次。默认 Driver 将拒绝事实交给下一轮模型决策。插件 Driver 可捕获 SDK 同名异常，自行选择下一步。
  新请求遵循同一套用户预算、计费和取消规则，拥有独立的 turn 和 request 身份。
- Host 在一次 SessionCommit 中关闭失败请求、清理 Draft 并追加 `role=harness`、
  `semantic_tag=model-output-correction` 的消息。正文说明整批未执行、具体错误，以及参数解析失败时最多 1024 字符的诊断片段。
- 纠错消息持久保留，成功后不删除；既有历史消息不修改。失败正文、推理和首个非法调用的诊断保存在该消息 metadata，
  不参与 Provider 投影。请求消息前缀在上下文配置稳定且未触发正常压缩时保持一致；纠错不引入专用历史重写。
- Provider 可在普通回答或工具调用响应中产生一个 `continuation` 事件；执行器只接受一个类型化 artifact，
  与对应 assistant 消息原子提交。可见思考文本与原生续接状态分别保存。
- `done` 只携带完成边界和 usage，不重复携带工具调用，避免增量流和最终快照成为两个互相竞争的真相来源。

## 预算与暂停

软预算只在 durable 模型回合边界检查：

- 下一模型轮次；
- 累计输入 token；
- 累计输出 token；
- 已用时间。

超过软预算进入 `paused`。配置 token 预算但已有请求缺少用量报告时以 `usage_unavailable` 暂停；
无计量端口时不能配置 token 预算，轮数与时间预算仍可使用。上下文无法安全构建时以 `context_blocked` 暂停。
预算未配置时不限制运行轮数。

## 排队输入

输入接受写入独立 `InputRecord`，Session 的 `pending_input_ids` 保存 FIFO 身份。每项完整保存 `source` provenance、`role`、
可选 `semantic_tag` 及其属性和交付模式。带属性的输入可以使用空正文表达状态。
输入提供方分别声明这些字段。队列按交付模式消费输入。

- `follow_up`：当前 Run 完整结束后交付，每次消费创建一个后续 Run；
- `steer`：当前 model turn 完整结束后交付，作为同一 Run 下一轮模型请求的新 canonical 消息。

交付模式只决定消费位置，不决定内容类型。用户消息可组合正文、技能引用、上传附件与原文件引用，也可仅包含引用或附件。
空闲会话在 Run 边界消费待处理输入，包括尚未交付的 steer。用户输入通过同一接受入口固定技能指令和文件身份；
消费时通过同一消息装配管线生成正文及附件观察，再由所处边界提交到新 Run 或当前 Run。

每项还显式保存生产来源：

- `user`：真实用户输入，可以携带用户资源引用；
- `host`：OURO Host/Application 产生的输入，必须携带稳定 `host_source_id`；
- `plugin`：插件产生的输入，必须携带完整 plugin/contribution/generation/contract provenance；
- `delegation`：只允许专用 `DelegatedTaskInput` 启动已准备好的 child Run，必须携带 `delegation_id`，
  该提供方显式声明 `role=harness`。

`InputRecord.source` 标识每条输入的生产者，`Run.origin` 标识本次运行的启动方式。直接执行用户输入并启动
新 Run 时记为 `origin=user`。调度器消费纯用户输入批次时记为 `origin=follow_up`，首次消费也遵循这条规则。
两种入口都记录 `trigger=user`。批次含其他来源时，由首条非用户输入确定新 Run 的来源与发起者。
交付给已有 Run 的 steer 沿用该 Run 的身份与来源。

role 不改变 producer provenance，也不授予直接用户权限。Host 和插件输入不能携带未经对应 use case 验证的用户资源
引用；delegation 输入可携带 Spawn 时已验证并复制到 child Session 的资源引用。未知来源、Host 来源缺少 source id、
插件来源缺少完整执行归属、delegation 来源缺少 relation identity，或缺少消息三维契约字段的持久化项均明确报错，
不在查询中移除、不按来源或历史默认值补全。

默认 Driver 在接受模型工具提议前读取 steer。有新指示时，下一轮模型同时看到这条指示和原提议未执行的事实。
已接受的工具请求及其结果构成完整帧，此后到达的 steer 在结果提交后交付。`queued_inputs.consumption_mode` 决定每个
消费边界只取一条（`one_by_one`）或取出当时全部符合交付时机的消息（`all_at_once`）。过滤不同交付模式时，
符合条件的消息保持原始入队顺序；较早的 follow-up 不阻塞较晚 steer 在 turn 边界生效。逐条选择只读取首个完整消费单位，
提交时只复核本次选中的输入身份与状态，不重复加载队列中其他输入正文。
Run 边界的合批要求 Driver 绑定与输入策略检查状态一致，不按技能、文件或正文区分。
每份输入保留自己的身份和消息关系；合批不拼接用户正文，也不拆分一份输入中的引用或附件。

队列项具备唯一 id。完整消费单位通过 `SessionCommit` 一次提交消息、逐节点 Harness 锚点、队列消费与
Session 投影；没有独立 acknowledge 阶段。原始接受事实和小生命周期状态在撤销消息后仍保留，重试不能重新接受同一输入。
直接等待执行的 `RuntimeService.run` 在同一 Run 启动决定中接受并消费输入，避免先持久启动、后追加输入的中间态。
Host 的 Driver 选择在存储锁外执行，进入接受事务后重新检查身份，竞争者只能有一次新的接受通知。

审批和 AskUser 恢复属于原 Run 的同一锁事务。恢复后即使 Run 已 completed，也不能在该锁的作用域内递归
启动 follow-up；后续 Run 必须等恢复入口释放非重入 session run lock 后再取得新的锁。

## 子智能体等待

模型侧 `SpawnAgent(execution_mode=sync)` 不在工具 handler 内轮询 child。原 SpawnAgent 所在
对应 `ToolCallState` 保存 durable `AgentWaitRequest`。父 Run 执行完就绪项、收齐在途 handler 后才停驻并释放 Supervisor 的执行名额。
审批可作为主要等待原因同时展示，各同步子任务保留独立的回执。child 终态后，application 按原 parent session/run/batch/tool-call
identity 解析该调用并恢复同一父 Run；重复结果通知只会命中已经解析的 checkpoint，不创建第二个父 Run。
每个同步 SpawnAgent 的 wait 固定引用它创建的 Delegation 和 child Run；Host 批量等待不进入该持久协议。
AgentService 在 child 调度前把同步等待绑定到当前 started Call attempt，独立保存匹配原等待的确定 Outcome；
child 在父执行停驻前完成也使用同一绑定。恢复任务只传递身份与 resolution，不携带结果正文。
Runtime 从存储读取该 Outcome，将引用、等待结算与父 Run 恢复状态同提交，再进入扩展回调；回调异常使用普通批次
失败边界。取消或撤销使恢复提交失去授权时，既存观察保持不变，执行不继续；既有未知反馈也不会因此改变。

child 本身仍执行普通 `InnerAgentLoop`、ToolBatch、Approval、AskUser、预算与恢复状态机。父子关系和结果交付由
application 的 durable Delegation 编排，core 不递归调用 RuntimeService，也不维护另一套 child 执行状态。

## 取消语义

- `abort_run` 先持久化取消意图 `abort_requested`，再通过 `settle_run_abort` 通知原执行的 `AbortSignal` 并等待收尾。
- 命令原子提交中的取消意图直接交给 `settle_run_abort`，不再次请求取消。已结算或已恢复的执行不会被迟到的收尾请求取消。
- 原执行完成所属工作和结果结算后才进入 `aborted`。无活动执行者时由 Runtime 在同一状态校验边界结算；有 reservation 的排队工作复用其所有权。
- Provider stream、工具和子进程通过协作式轮询观察 signal。
- 未知外部副作用不能因恢复而自动重放。
- terminal Run 的后续迟到写入不能把 Session 恢复为 running。
- 工具取消后的确定迟到返回通过原 Call/attempt 独立保存，历史发布与业务提案资格保持撤销；没有实际返回时保持
  unknown_outcome。同步、异步、worker、恢复回调与 application Agent control 均遵循
  [工具取消契约](tools-and-interactions.md#取消与进程)。

## 进程内监督

`RuntimeSupervisor` 在 RuntimeService 外管理跨 Session FIFO 队列、全局并发上限、状态快照和 Host 订阅。
并发上限只约束该 Supervisor 的执行工作，不是跨进程全局配额。
它不复制本节的 durable Run 状态机。Host detach 只关闭订阅；explicit abort 通过 RuntimeService 提交取消意图并结算；
shutdown 在有限时间内 wait 或显式 abort。未在超时内完成的 Run 在下次运行或提交所属 Session 时由
SessionStore 定点恢复；Host 的历史展示读取不触发恢复，进程启动本身也不扫描历史 Session。
`waiting_child` 与其他 durable waiting 状态不占 execution permit；child 或恢复后的 parent 作为独立工作重新进入
既有 FIFO，不增加第二个 worker pool。

普通交互输入使用 `UserInputRequest` 和 `submit_user_input`：先校验并持久化输入，再复用既有队列调度消费。
受理不等待 execution permit；活动 Session 的追加输入交由现有执行者按队列策略消费。输入保持 `source=user`、
`role=user`，模型、推理、workspace、权限/交互模式、附件、资源引用、技能及队列模式保留原有语义。
已有空闲会话的审批与交互模式选项随输入受理原子提交；直接运行时随首次输入与 Run 启动提交。
Prompt Policy 拒绝或受理提交失败时，不改变这两项模式。提交时重读会话，活动会话不接受随输入改变模式；
相同模式的追加输入沿用现有队列规则。独立的会话设置命令具有自己的提交边界。
`RuntimeService.run` 提供直接等待执行的底层接口。独立 Runtime 的调用方持有执行容量；装配 Supervisor 时，
Runtime 通过窄调度回调交出后续输入的推进责任，后续 Run 重新进入共享 FIFO。

会话调度以 Session 和 history epoch 标识待推进工作，不绑定某一张输入回执。输入受理、执行结算和显式接管都进入
同一推进入口；取消某条输入或重试已消费身份不影响其他待处理输入。每次执行前按当前持久队列选择一个完整消费单位，
已有活动 Run 或执行者时保留推进责任。跨 Host 或挂起交互的机会变化复用 Session 状态订阅，不读取流式正文或扫描历史。
普通 Run、交互恢复和压缩结清后都释放执行权并通知调度；Run 的失败或中止不撤回其他已接受输入，也不自动重试原操作。
调度先读取 Session 头判断队列与占用，执行准备再加载所需执行状态。未消费输入的执行准备失败保留输入并报告错误，
不改变前一个 Run 的结算结果；显式继续可重新安排，没有可恢复 Run 时，继续入口可执行已有 pending 输入。

TUI、AgentService 和任务系统共享会话推进保证。Delegation、任务 occurrence、预留 Run 身份、授权及结果结算仍由对应
领域拥有。调度不重新创建这些身份，不把任务恢复转为指令重放，也不等待整个会话队列清空才返回某次执行的结果。

请求携带稳定的 Session 和 input identity。相同身份与内容的重试按接受记录及生命周期状态返回小回执，消费后仍能定位消息和 Run。
仍在持久队列中的输入直接返回待消费回执，不搜索历史消息；队列移除与消息写入共享消费提交边界。
身份对应不同内容、已取消或已撤销的输入不能重新入队。回执表示持久受理，`UserInputSubmission.wait` 是可选的结果等待，
多个输入共用一次会话调度时，等待者按自身的输入身份取得相应 Run 的结果。取消等待不取消执行。提交在移交 Supervisor 前取消不会受理；移交后由 Supervisor 完成受理与调度，
即使 Host 尚未收到结果也可能已成功，Host 用原身份查询或重试。普通输入的私有执行回执在工作结束后释放。
继续运行、审批和 AskUser 使用同一 Supervisor；Host 放弃等待时可 detach 回执，完成后自动回收。

shutdown 先收束已移交的短期受理任务，再对已调度工作应用既定 wait/abort 策略。
显式取消尚未开始的普通输入工作同时撤回其待消费用户输入。Session 执行锁已被另一进程取得而 Run 尚未发布时，
消费者等待该执行者发布 Run 或释放锁，再读取当前输入事实；不重复入队或启动第二执行者。

durable Run 等待与本地执行回执分别表达结果可用和调度占用释放。一个已持久化的 queued 后续 Run 若遇到同一
Session 的前一个本地工作尚未收尾，只有在前一个 Run 已进入终态时才等待其回执释放，再核对当前 Run 与调度
占用后入队；运行中的前驱和同一 Run 的重复提交均拒绝。
接纳持久 queued Run 时，Supervisor 经 `RunExecutionOwnership` 取得该 Run 的 Session 执行锁，并在锁内
复核 queued 身份。开始执行时一次性移交同一把锁，交接没有无主窗口；接纳取消、排队终止、关闭或执行前失败均
释放未移交的锁。恢复、普通输入、插件输入与 Host 输入读取相同的原生所有权，其他 Host 也能识别排队工作。
终止本地排队 Run 时由其 reservation 授权结算，无须等待尚未开始的 worker；进程失去所有权后仍按原规则恢复。
终态收尾检查待处理输入时只读取当前快照；已接受但尚未执行的后续 Run 仍属于活动工作，不能由前驱的收尾路径
判定为崩溃遗留。执行恢复仅在明确的恢复入口进行。

`RunExecutionOwnership` 是 Runtime 内唯一的进程内执行所有权组件：它取得/释放 Session run lock、登记和释放
AbortSignal，并从 durable Run 轮询 abort 事实。它不写 Run status、不发事件，也不处理 queued input 或 terminal
产品语义。Run 命令由 `RunLifecycle` 负责。`RuntimeService` 的审批、回答和子任务返回入口将锁内裁决与提交交给
`ParkedRunExecution`。问答携带所属 Run、批次、Call 和提问修订。通过 Supervisor 提交时，显式观察身份随回答入队。只提供 Run 的调用在受理时捕获当前问题。执行者在锁内核对同一个问题，再调用工具的回答处理器。过期回答不改变等待状态。
Run 进入终态后，Runtime 先处理 Agent 结算和 continuation，发布相应通知并释放 Observer 与目录租约。

完整 LocalApplication 在 Runtime、Plugin catalog、Supervisor、AgentDefinitionService 和 AgentService 全部构造后，
通过一次性 `bind_extensions` 绑定完整 Host 扩展组合。绑定不可重复，Agent controls 不能脱离 matching definitions
单独注入。裸 Runtime 可独立执行。输入受理、Driver 和终态收尾读取同一份宿主绑定。
前台重试先按输入身份查回执；新输入按目标会话取得执行权。后台提交在持久受理后返回回执。

`RuntimeActivitySnapshot` 是 Host-facing 投影：Run、ToolBatch 和 ToolCall 提供 durable 权威状态，模型增量
及 compaction 事件补足响应中的瞬时阶段。投影必须能从当前 Run、请求头、Call 和 Draft 重建；`Session.status` 继续保持粗粒度，
不得扩张为 UI 状态枚举。活动订阅是可选能力，正文与状态观察共用事实补齐管线。

`RuntimeToolCallActivity.status` 表达调用的生命周期阶段，Host 据此派生活动展示。`argument_stream_tail` 只保存 `streaming`
阶段的有界参数预览；正式调用接管或流式调用取消、失败时清除，预检、审批、执行和终态使用 `arguments`。
批次事件与 durable 快照投影不继承流式参数预览，Host 不以预览文本是否存在判断调用是否仍在运行。

工具批次在 `tool_batch_planned` 前持久化 planned calls 和 `tool_preflight`，结果写入 canonical messages 前产生
`tool_batch_results_committing`。`tool_batch_started` 携带预检后的逐调用状态，交互恢复与调用完成事件也携带
精确 ToolCall status；Host 不得仅凭 `is_error` 推断 aborted/failed。因而 Host 不需要从相邻事件间隙猜测
预检、执行结果和提交阶段。

批次暂停由纯 `tool_batch_suspension` 统一判定。优先级固定为 approval -> child join -> user input；该结果同时
给出 Run status、Run phase、batch phase 和拥有暂停原因的 ToolCall。preflight、并发 outcome checkpoint、执行
结束以及 interaction resume 均复用此规则，不得各自扫描 calls 后拼装不同状态。

Runtime 在一个环境绑定内惰性构造并复用 `ToolCallCoordinator`。新决策或等待恢复重新绑定环境并使协调器失效；
工具执行和 resume 前检查当前 Session controls、ToolPolicy、权限 override 与委派下限。非 resumable 问题的回答直接
形成原调用结果；resumable 回答在回调执行前持久化为 running 调用及 AnswerResolution。缺失或不匹配的工具形成
同一调用的错误结果；回答保持原问题归属，不成为对另一操作的批准。中断的 running/resume 调用按未知结果恢复，
不自动重放。

## 失败语义

- 配置、持久化和 session lock 错误必须保持类型化异常。
- Provider 失败转换为模型流 error event，再由原生 Driver 执行边界结束 Run。
- Observer 和 Host event sink 失败隔离为 diagnostic/event，不破坏 durable Run。父子终态级联、等待解析与结果固化属于
  `RuntimeService` 的显式 terminal semantic boundary，不得挂在观察型 event sink 上。
- 工具失败作为 `ToolResult` 回灌模型；协调器自身失败才结束 Run。

## Harness 提交与历史撤销

Run 在开始时绑定 history_epoch。模型、工具、Controller 和续跑操作捕获基准 Harness，并在原生提交边界
检查代次及实际使用的状态前置条件。消息和对应状态变化按逻辑顺序一起提交；回调不持有 Store 写入器。

应用在取得会话执行所有权后撤回 canonical 消息，活跃执行未结清时要求用户先中断。
编辑通过 `UserInputRequest.edit` 指定主会话中的直接用户消息及观察到的历史范围。应用按切口前的 Harness 检查控制器和输入策略，
在同一次原生提交中撤回旧后缀并将替换输入排在保留输入之前。Supervisor 从替换输入开始执行，保留输入维持相对顺序。
`RuntimeService.undo` 通过 `SessionService.undo` 单独撤回指定用户输入。取消待消费输入按队列身份结算。
撤回已消费输入时恢复消息前 Harness，清除当前/最近 Run 与旧许可，再协调绑定旧历史的子会话。保留的其他用户队列项不因撤销
自动运行，旧 child 交付、审批、工具恢复或 Continuation 不得进入新代次。

`/continue` 不追加输入，同代次中断通过合法检查点继续并保留原 Run 预算；历史被撤销后创建新 Run，
从现有 canonical 前缀准备请求。恢复入口只处理所有权、历史代次、终态结算和工具帧恢复。
模型循环在预算允许的下一请求边界解析当前 Session 模型；原生协议附件的兼容性由适配边界处理，
不限制任务切换模型后继续。具体契约见[消息撤销与会话继续](../guides/session-history.md#会话继续)。
模型轮次准备属于 InnerLoop 的失败边界，插件契约不可用必须终结 Run 并保留诊断，不能遗留运行态。

完整语义见[会话撤销与 Harness 状态规格](session-undo.md)。

## 验收证据

- `tests/core/test_inner_loop.py`
- `tests/core/test_run_transitions.py`
- `tests/core/test_tool_batch_transitions.py`
- `tests/application/test_run_ownership.py`
- `tests/application/test_runtime.py`
- `tests/application/test_tool_call_batches.py`
- `tests/application/test_session_scheduling.py`
- `tests/application/test_queued_inputs.py`
- `tests/application/test_queued_input_modes.py`
- `tests/application/test_events.py`
- `tests/application/test_agents.py`
- `tests/providers/test_openai_chat_completions.py`
- `tests/architecture/test_boundaries.py`

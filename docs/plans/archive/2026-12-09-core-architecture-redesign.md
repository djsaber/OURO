# OURO 核心架构审查与重构方案

2026-12-09 定稿。基线为本地 `dev` 的 `61f75b18136f`，包含比本地 `origin/dev` 多出的 Supervisor 重构。最近标签为 `v0.4.11`。本文给出目标设计、迁移顺序及验收依据。下文的「现行」指该提交的源码或规格，「目标」指建议的内部行为。源码链接和行号均对应该基线。[仓库设计指引](../../../AGENTS.md) · [代码组织](../../architecture/code-organization.md) · [运行规格](../../specs/runtime.md)

## 1. 总体判断与对原方案的裁决

**如果从头设计，我会以会话能提交什么、执行者何时交还控制权、插件在何时可被调用为界来划分核心。** 三条边界在没有 CLI、没有插件、换了存储后端，甚至进程重启以后仍然有意义。按 `RuntimeService` 的方法组拆出启动服务、决策服务、等待服务，再让它们互传一个可查询所有能力的对象，会保留今天最贵的工作量——改一条规则之前，先还原哪一方看到的是已提交状态。

| 初稿主张 | 审查决定 | 维护者真正少做的工作 |
|---|---|---|
| 优先拆开 Runtime，为每次尝试和每轮决策建立对象 | 撤回独立的「拆 Runtime」工程和对外传递的大决策对象。保留 Runtime 的嵌入入口，取消其作为内部服务查找入口的职责。把锁内重读、接受输入或继续、释放和结算放回各自完整用例，沿用现有执行锁和 Run 资源所有者 | 改一次排队启动时能在启动用例内读完从抢锁到交还的路径。改请求前缀时甚至无需打开启动用例 |
| 把控制、工具、父子交接统归执行层，Agent 工具归位列在末期 | 将**会话控制提交与工具等待的决定权**列为首要结构改动。父子交接优先明确「结果已产生、父方已发布、委派已确认」的协议。只迁移 Agent 工具的内部信封几乎不改善这两处 | 一条释放规则不用在命令、工具、续跑入口各写一次。改同步结果确认只需读委派和它依赖的父调用提交凭据 |
| 所有贡献逐步统一到一种内部家族和投影 | 只合并确实共享注册和投影的声明式条目或回调。长期保留可热换的工具组、后台服务和 Driver 恢复的专门协议。宿主有一个代次发布决定，但有多种不同的资源寿命 | 普通提供方不用动启停引擎。后台服务交接不必让请求目录、工具权限或模型认识服务实例 |
| 可写工具定义和悬空请求头排在架构重画之前 | 三个正确性修复分别验收、发布。本轮新增同批释放多个激活时遗漏后一个问题，列入阶段 1c。工具定义隔离是依赖稳定选择的前提。悬空头修复可独立推进 | 无需等一次大迁移才能修损坏提交，也不会误将权限复查、未知外部结果等必要行为一并删除 |

**长期保留的边界**是本地受理与调度、原生执行与会话提交、模型协议与上下文、工具尝试与外部效果、委派结果与父会话消费、插件装载与能力使用。**应当消失的边界**是把同一次启动切成闭包两半、按 Run ID 往返查本轮数据、三种生产者各自推算要撤销的激活，以及每增加一种普通贡献就复制一排准备和转发字段。目录分得多少对这些问题没有决定作用。

### 实际变更如何支持这个判断

从 `922c625` 的基础框架，到 `760081a` 引入原生 Harness 检查点与可恢复提交，再到 `2a227d5` 发布可扩展插件平台，OURO 逐步承担了跨重启、跨版本、跨执行者的产品责任。今天的核心不可能还只有一个模型循环。容易消掉的是同一业务决定被不同组件重复解释的那部分成本。

下表按 `git diff-tree` 将单个提交中的路径分别归入 `ouro/`、`tests/`、`docs/`。历史提交中的文件名与当前 HEAD 有差别。数目用于定位调用链，同一提交中的其他需求不能全部算作该链的成本。

| 真实变更 | 源码 / 测试 / 文档 | 需求本身要求的改动 | 当前结构额外带来的改动，或应当保留的边界 |
|---|---:|---|---|
| `02a870f` 区分系统提示提供方与会话观察 | 35 / 19 / 8 | SDK、worker、已有插件、提示构造、观察落史的语义都改变 | 新种类还要贯穿宿主基线、贡献中间记录、投影目标、目录、租约及 Runtime 接线。当前 inventory 已统一适配顺序，平行字段表仍在 |
| `67e13c6` 子智能体消息进入会话输入队列 | 11 / 4 / 3 | 父子身份、去重、投递时机、CLI 和内置工具行为确实要变 | 受理时预留、稍后启动、恢复认领分别解释后继身份。执行入口还要亲自接续委派。近期已合并两处交接，应接着收回入口对交接细节的知识 |
| `986ff19` 摘要复用会话前缀 | 7 / 3 / 5 | 摘要的系统前缀、工具、帧及媒体投影需要一致，摘要有自己的路由和预算 | 同一次请求所需素材还要通过 Runtime、Driver 和上下文准备器多次按 Run 查找。调整摘要算法没有理由涉及宿主装配 |
| `4fa7016` 插件发布期间保住宿主工具更新 | 3 / 2 / 3 | 两个独立写入者必须按各自修订发布 | 将基线与目录成对发布已解决该交错。保留这项修复。它同时暴露了“结构已发布”和“成员定义已固定”是两种保证 |
| `61f75b1` 受理作业直接进入 Supervisor | 2 / 3 / 2 | 排队、唤醒、预留执行权和重试属于宿主调度 | 已经删去私有命令包装，worker 直接执行已选操作。后续重构沿用这一结果 |
| `28fe55d` Skill 提示改为每项一行，`241c95a` 增加 TUI `/context` | 分别为 1 / 6 / 1 和 10 / 3 / 2 | 前者只改提示生成。后者涉及查询 DTO、命令、交互与呈现 | 两者都是合理传播。后者从已保存请求直接读结果，没有穿过模型执行或存储格式升级 |

在 `v0.4.11..HEAD` 的 65 个非合并提交中，`application/runtime/service.py` 被修改 21 次，`plugins/lifecycle/runtime.py` 17 次。前者同时承担模型、输入、Agent、技能和调度变化，后者确实有许多属于同一发布事务的变化。以下建议依据各自负责的决定，不能用两个热度数字得出同一拆分结论。[摘要准备](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/context/compaction.py#L453) · [近期目录发布修复](2026-12-08-core-runtime-boundaries.md) · [近期调度修复](2026-12-08-session-dispatch.md)

`4553fab` 又给出了一个直接反例。让同批就绪工具跨过兄弟调用的等待继续执行，涉及批次投影、调度、停驻与冷恢复，修改这些消费者有行为上的理由。把同一个等待优先级写进多个消费者才是框架额外造成的牵连。当前 `primary_tool_wait` 已经是共享定义，设计应当建立在这项简化之上。[批次状态投影](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/core/tool_batch_transitions.py#L41) · [活跃批次](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/tool_calls.py#L636) · [冷恢复](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/sessions/recovery.py#L355)

## 2. 缺陷、风险与保留判断

| 分类与优先级 | 现象与根因 | 影响面和取舍 |
|---|---|---|
| 必须修复，P0 | 注册后的工具定义仍有可写别名。两后端在终态提交时对悬空最近请求头给出不同结果 | 分别破坏模型所见工具的一致性、同一持久契约下的失败语义。复现与预期见下文 |
| 必须修复，P0 | 已停驻的一批有两个不同激活拥有的问题。一次释放二者时，第一个取消动作清空了会话的活动 Run 指针，第二个问题仍是 `waiting_user` | 正式 Run 已中止，问题记录与释放回执却随原激活顺序而变。按已有插件契约修正，先于控制模块重构独立交付，见 4.1 与阶段 1c |
| 主动重画，P1 | 控制变化虽有共享的 `stage/commit`，命令汇总 released IDs，工具按前后态求差，续跑从已接受计划转交 IDs。取消等待还要懂运行所有权、排队归属和工具检查点 | 控制释放及其副作用应只有一个提交解释者。批次正常推进和崩溃归类各自拥有不同事实。边界见 4.1 |
| 主动重画，P1 | 模型绑定把快照写进 `_resources[run_id]`，返回一个 Run。工具清单从闭包取，准备器又从 Runtime 反查 Driver 的提供方，手动压缩自己拼齐另一套参数 | 改摘要前缀、Driver 舍弃响应或审批恢复时必须理解彼此的资源寿命。拆出局部准备操作并限制借用范围，见 4.2 |
| 主动重画，P1 | `AgentService` 同时提交子作业、观察终态、存原始结果、恢复父等待、确认投递。在线观察、等待者、定向恢复以不同顺序进入同一组事实 | 需要一个可由这三个入口重复调用的委派判定。保留父会话和委派根之间两个真实提交边界，见 4.3 |
| 主动改进，P1 | `LocalApplication.from_runtime` 从 Runtime 取对象、建 Supervisor、再回绑 Agent。启动用例取得锁后回调 Runtime 做真正的启动。绑定扩展还会重建模型端口 | 这是运行时依赖环。按完整用例逐段收回，见 3。单纯替换为一组注入参数无法降低修改成本。[启动两端](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runs/start.py#L93) · [装配](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/local_application.py#L252) · [端口后绑定](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runtime/service.py#L510) |
| 主动改进，P2 | 封闭 inventory 已有 16 项，每项已有 SDK/worker/准备/资源适配选择。普通回调的身份、prepared 字段、按名称反射的 targets、目录和租约访问器仍镜像彼此 | 只压缩普通条目的宿主表示。在确有新资源语义时允许改宿主，见 4.4。[清单](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/plugins/contributions/inventory.py#L71) · [平行结构](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/plugins/contributions/models.py#L72) · [投影](../../../ouro/plugins/contributions/projection.py) · [目录构建](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/plugins/catalog/snapshot.py#L481) |

### 三个独立正确性修复

**工具定义所有权。** 用真实 `ToolRegistry.register` 注册一个带嵌套参数 Schema 的本地工具，经 `ExtensionCatalogBase.capture` 和 `build_extension_catalog` 取得旧租约。保留租约，修改注册者原对象的一个参数说明，租约所读的说明从 `one` 变为 `two`，宿主工具修订号仍为 `1`。这是首轮的纯内存实验。目录成员列表没有改变。面向 Host 的 `available_tool_definitions` 已深复制。复现路径是注册者持有的引用，及内部注册表共享的定义。[注册与快照](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/tools/registry.py#L36) · [定义字段](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/core/tools.py#L46) · [Host 查询](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runtime/service.py#L805)

现有冻结禁止结构写入，复制映射保留了可写的 `Tool`、Schema 和 metadata。工具组、基线变更重投影时又可能经 `replace_owner` 对无关工具重新做定义校验。直接跳过校验无法恢复历史决策的内容稳定性。应在接收可变定义的一侧断开可写别名，发布后共享宿主拥有的只读数据。新定义通过显式替换发布。批准后的当前权限和 gate 仍需在执行点判断。将“固定了什么”和“执行时仍要看什么”分开，能同时修复行为、消除重复工作。[发布包装](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/plugins/catalog/bindings.py#L61) · [定义与调用参数的两类校验](../../../ouro/tools/schema.py) · [已有决策连续性测试](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/application/test_environment_continuity.py#L171)

**最近请求头的提交语义。** 在临时目录上分别初始化 Files、SQLite，复用现有请求提交夹具，先发布一个正常请求，随后仅删除对应的请求头，保留最近请求指针。从同一公开存储入口 `commit_session` 提交该 Run 的终态。Files 报 `PersistenceError`，读回 Run 仍为 `running`。SQLite 提交成功，读回 `completed`。该实验验证的是已有损坏数据的处理分歧。[请求提交夹具](../../../tests/sessions/test_request_commits.py) · [Files 取头](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/sessions/backends/files/commits.py#L251) · [SQLite 取头](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/sessions/backends/sqlite/commits.py#L187) · [共享读函数](../../../ouro/sessions/sqlite_requests.py)

两边都调用 `SessionCommit.current_request_source` 和 `prepare_session_commit`，但在进入同一决策前，Files 的读取检查指针、身份与普通请求用途，SQLite 提交路径的内连接把悬空与从未有头都读成空。**无指针的合法会话继续按现行语义结算。有指针且目标丢失、归属错误或用途不符时，拒绝依赖它的提交并报告损坏。** 核心无需扫描全历史，也不应在普通提交里暗自修复历史。调用操作确实依赖该头时才读取。Files 的重放或正文清理仍可额外需要最近头。[会话决策](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/core/session_commits.py#L94) · [会话持久化规格](../../specs/session-persistence.md) · [前次审查的其他损坏样本](2026-12-08-core-runtime-boundaries.md)

实现时先隔离注册者和公开读者的可写引用，保留现有参数校验。投影复用已验证的定义属于后续性能改进，可独立回退。请求头修复只需要统一本次提交所依赖事实的解释，保留 Files 日志重放、SQLite 原生事务和合法空头路径。两者都无需改既有数据格式或重写整个存储层。

**多激活释放的取消归属。** 一次命令已经释放了两个激活，实际只有其中一个问题收到 `SessionControlReleased`。第 4.1 节给出两后端复现、回执和修复后的精确状态。修复可直接落在现有提交者内。

### 接受的复杂度

保留 `SessionCommit` 的条件提交、Files 恢复和 SQLite 事务，保留工具 start/outcome 与正式反馈分离、使用前权限复查、Driver 精确恢复、代次 gate 和在途调用排空。每项都对应真实的进程边界、外部副作用或授权变化。保留 Supervisor 的共享容量、裸 Runtime 的受支持入口和只读会话查询。从已保存的请求增加 TUI 或桌面视图，只需查会话并呈现，已有设计已经达到了改动集中这一目标。[提交准备](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/core/session_commits.py#L242) · [权限与检查点](../../specs/tools-and-interactions.md) · [只读查询](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/sessions/service.py#L409)

Skill 的发现、显式引用受理与下一请求生效各有时机。保留 workspace 绑定、观察游标与断线追赶、Provider 协议和认证适配、独立定时 occurrence。私有插件数据的锁、路径和维护进程可在下一次运维功能改动时归入现有本地适配处。单独搬迁它们，或给 `SessionRepository` 的每个方法建端口，均不进本轮关键路线。[Skill 设计](../../design/skill-system.md) · [会话观察](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/observations/sessions.py#L65) · [认证](../../architecture/authentication.md) · [定时任务](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/tasks/execution.py#L88) · [维护入口](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/plugins/service.py#L718)

## 3. 从头设计时采用的核心

框架负责执行用户授权、审批要求和预算约束，并依据持久记录说明动作是否执行、结果是否送达、重启后能否继续。外部动作的结果尚无凭据时，应明确报告未知。在这些约束内，如何拆分任务、选哪个工具、是否委派、失败后换一种方法还是询问用户，以及结果是否足以完成用户目标，默认由 Agent 判断。对当前模型常犯的错误，优先给出能据以纠正下一步的反馈、提示或可选策略。只有用户授权或执行正确性确实需要的限制才进入核心。

| 长期边界 | 唯一拥有的决定 | 可直接依赖的相邻能力 |
|---|---|---|
| Host 与 Supervisor | 本进程接受哪项工作、何时分配执行名额、如何观察与关停 | 输入受理、原生 Run 操作、已提交的事实。handle 是本进程回执。事实的身份在存储中 |
| 会话的启动、显式继续和工具交互用例 | 给定输入或回执能否启动、沿用还是创建 Run，何时取得和交还执行权 | 现有 `RunExecutionOwnership`、存储、Driver。需要委派后继时直调委派操作 |
| 会话控制与原生批次 | 控制激活和释放的有效性及连带效果。批次各调用当前能否执行、停驻、恢复、发布 | 前者在提交时读取控制、归属和批次事实，后者提供调用事实与纯状态投影。插件经有归属的提议参加 |
| 模型请求与上下文 | 本次请求何时消费 steering、用哪些前缀/历史、怎样留存请求并派发。摘要决定自己的历史范围、模型路由和预算 | 使用执行段选定的输入，调用现有准备器、压缩策略与 Provider。Provider 接收协议所需的值 |
| 委派 | 哪个子 Run 属于父方哪个 Call，哪个结果应恢复父等待或投递后续输入，什么算送达 | 读子终态和父原生提交事实。向 Supervisor 交现有作业。通过原生工具入口推进父 Call |
| 插件宿主 | 包、运行模式、候选、可见目录、门控和退役。各类资源由其真实所有者收尾 | 实现应用侧使用的扩展契约。依赖库、worker、MCP、后台服务留在外侧 |
| 会话提交、查询与适配 | 一次操作哪些持久事实共同成功，怎样按事实查询。后端负责具体的事务或重放 | 应用调用已有窄查询和提交端口，Files/SQLite 实现端口。读侧不驱动执行 |

**源码依赖。** CLI/TUI/嵌入 Host 调用应用用例，应用使用会话与批次规则及自己需要的读写操作。插件和 Provider 适配器向内实现契约。上下文准备不导入 Driver、Supervisor 或插件生命周期。批次域函数不打开存储、不发通知。调度器不解读 Harness 草稿或 `delivery.policy`。保持同进程直接调用。持久性需要的操作号、epoch、激活身份和 attempt 沿用已有类型。每条边界都可以用一次普通调用说明其输入和成功事实，不引入通用管线解释器。

**Runtime 拆分的反证。** 今天的 `_start_inputs` 声明 `start/enqueue`，`RunStartExecution.execute` 抢锁、重读、再回调它们。要改「预留 Run 已被接走」必须看这两边。把两个回调变成两个策略参数，阅读集合原封不动。目标是将这两段**合回一个启动用例**，从已受理输入及其预留进入，锁内复核，分支提交，调用 Driver，按现行时序交还执行权并结算。已被接走就复用原回执/既有队列语义。显式继续有自己的停驻、终态和后继分支，手动摘要也有自己维护 Run 的完成条件。三者复用锁、取消与结算原语，各自的业务分支保持可顺读。凡是拆出来的类仍要调用方替它指定「先取锁再查目录再释放」之类的次序，就合回用例。[当前启动入口](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runtime/service.py#L1217) · [锁内启动](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runs/start.py#L93) · [显式继续](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runtime/service.py#L1422)

**组合根只做接线。** 先构造共享 store、注册表、预算和执行所有权，再构造请求、控制提交、Run 用例和 Supervisor。裸 Runtime 和受管 Host 共用同一组原生操作，各自选择内联推进或 FIFO。父 Run 能产生新的子作业，确有一次反向调用的需要。保留一个窄的宿主调度入口，在现有本地组合根连接一次。受管路径可先建现有作业队列和提交入口，Agent 只持提交/等待所需能力，worker 启动时取得已装配的原生操作。排入队列的工作可携带一次可执行调用，保留 `61f75b1` 已经简化过的派发方式。业务用例无需反查完整 Supervisor，关闭时仍由原所有者释放。在 `from_runtime` 装配已有实例的路径，共享其原有注册表和关闭权。观察订阅和插件启停时替换“已发布的内容”继续是动态的。请求/批次消费者无需在构造后被重新接线。验收包括裸 Runtime 和完整 Host 分别构造与执行，实际删除 `start/enqueue` 回调和准备器反查 Driver 的 lambda。仅把它们改成同义参数的阶段不交付。[宿主装配](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/local_application.py#L252) · [执行权](../../../ouro/application/runs/ownership.py) · [终态与解锁后的推进](../../../ouro/application/runs/completion.py)

## 4. 用真实路径检验边界

### 4.1 三种来源改变控制状态，哪个提交有权处理等待

**现行的共性和差异。** 已经存在合适的中心 `SessionControlCoordinator`。插件决定是否提议 acquire/release/replace 和自己的 Harness 状态。宿主归属提议，执行 声明的控制权冲突、操作归属和激活身份检查。三类生产者已有不同且必要的接受时刻。

| 来源 | 它独有的知识 | 接受点与现有额外接线 |
|---|---|---|
| 插件命令 | 目标 session、命令所属插件、输入批次、所选 Driver、可选 stop/continue | stage 的草稿与命令输入、continue 回执或 stop 在同次提交受理。目前调用方从多个 stage 结果汇集 released IDs，再传给 commit。[命令提交](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/plugins/commands.py#L149) |
| 工具调用 | 原调用的代次和执行契约、attempt、工具结果、正在回答哪一个 Call | 提问时的 Harness 草稿与等待检查点共同落盘。工具**结果**内的控制提议随有序反馈被接受。宿主检查竞争的 owner/control 提议，从草稿重新计算释放集，排除正在结算的那一条 Call。已存的原始 outcome 与正式发布可处在不同提交中。[工具提议](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/tool_calls.py#L750) · [问题检查点](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runs/lifecycle.py#L851) · [反馈发布](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runs/lifecycle.py#L1325) |
| 续跑策略 | 终态 checkpoint、绑定的激活和策略、decision ID、是否已被新 Run 或排队输入取代 | 计划可先持久化。结算重读 epoch、Harness 版本和消息头，符合条件时一次消费计划、提交草稿和后继输入。只能变更允许的绑定。重放已接受的计划不再调用插件。现由计划把释放集传给提交者。[计划物化](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runs/continuations.py#L425) |

**把释放时刻走一遍。** 设激活 A 拥有问题 Q，同批 S 仍就绪或在途。等待归属要看 Q 的 `interaction_controller_id + interaction_activation_id`、Call 状态及 Run/epoch。就绪 S 的存在只影响批次能否自然停驻。释放 A 还须检查同一激活名下尚未消费的输入、当前 Run 有没有活执行者、是否正由 Q 自己提交结束状态。插件与 Host UI 均看不到足以独立裁决的全部事实。

| 锁内读到的事实 | 现行决定，也是目标兼容行为 |
|---|---|
| 没有属于 A 的 `waiting_user`，或匹配者正是正在结算的 Call | 释放 A 并清理它拥有的待处理输入，其他激活和无关等待保留。单凭有一项审批等待并不触发这里的整轮取消。命令显式要求 stop 仍按该意图处理 |
| Q 已登记，Run 仍为 `running`，S 可推进或正在外部执行 | 释放提交持久标记 `abort_requested` 并记录停止原因，通知当前执行者。执行者拥有在途处理、取消和迟到结果的收尾权。释放者不能抢写一个看似已结束的 Run。实际已发生的 S 效果仍保留其尝试归属 |
| Q 已登记，Run 已在工具等待检查点，没有活的 dispatch 继续持有该段执行 | 释放提交将匹配的问题标为 `aborted / SessionControlReleased`，终止整批和该 Run，清理 pending approval、更新 Session 活动指针并记录事件。其他 Call 的事实不会被伪装为同一个问题或都被写上该错误。普通等待的优先级不会使它们在已中止的批次里继续执行 |

**两个激活在同一次提交中释放。** 在 Files、SQLite 的临时会话分别建立同一插件的两个真实激活，用批次夹具保存同一停驻 Run 的两个待答 Call，QA 归 A，QB 归 B。一次插件命令依次提出 release A、release B，沿原生命令入口提交。交换激活的保存顺序再跑一次，命令和问题顺序均不变。两后端得到相同结果。

| 现行结果 | 会话原有激活顺序 A、B | 会话原有激活顺序 B、A |
|---|---|---|
| 两个 Call 的持久事实 | QA 为 `aborted`，结果带 A 的 `SessionControlReleased`。QB 仍为 `waiting_user`，无取消结果 | QB 为 `aborted`，结果带 B 的错误。QA 仍为 `waiting_user`，无取消结果 |
| 命令的两份释放回执 | A、B 都是 `changed=true`，只有 A 的 `data` 含 `cancelled_run_id` | A、B 都是 `changed=true`，只有 B 的 `data` 含 `cancelled_run_id` |
| 整体状态 | 两个激活均移除。Run 与 batch 均为 `aborted`，Session 为 `idle`、`active_run_id=None`。一个 `run_aborted` 事件 | 相同 |

`commit` 遍历的是提交前的激活列表。第一次 `_cancel_pending` 得到终态 Run 和清空活动指针的 **Session 草稿**，循环把这份草稿传给第二次调用。后者在 `active_run_id is None` 处直接返回，尚未读取批次。两个步骤在同一次原子提交中，故障发生在锁内计算阶段。第二个回执仍可包含自己另外取消的队列 ID，但取不到这个 Run ID。残留问题也无法通过已中止的 Run 正常回答。[取消循环](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/session_controls.py#L333) · [空指针提前返回](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/session_controls.py#L617) · [Run 到 Session 的投影](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/core/run_transitions.py#L25) · [逐项生成回执](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/session_controls.py#L473)

**修正结果。** 保留两个控制变更、整轮中止、单个事件、清除 pending approval 和自释放 Call 的排除规则。宿主契约要求每个匹配的待答交互都以 `SessionControlReleased` 取消。锁内从同一份提交前的 Session/Run/batch 一次算出按激活归属的命中，再共同写入。QA、QB 均为 `aborted`，各自的错误携带自己的 controller/activation，两份释放回执均带同一 `cancelled_run_id`。按激活归属处理各自的排队输入。无匹配 Call 的释放不借用别人的 Run 回执。批次与 Run 只终止一次，交换激活顺序或命令顺序均得到相同业务结果。原有单值 Run/batch 取消元数据沿用原激活顺序中首个命中者以兼容旧读者，各 Call 的结果和逐项回执才表示完整归属。这是对现行多激活行为的修复，单激活语义保持原约定。[插件对待答交互的约定](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/docs/specs/plugins.md#L780)

**目标写边界。** 命令、工具与续跑交给同一现有提交者的材料是「已接受的控制前后态 + 该来源自己的提交内容」，工具另外提供正在结算的 Call 身份。接受点在原会话 mutation/条件提交内校验原头，一次求出已释放激活，按整个集合一次检查当前批次和归属输入，组合控制/Harness 修订、输入变化及取消事件、stop 或 Run/batch/call 变化、原来源的反馈帧/回执/续跑结算。写入仍是一个 `SessionCommit`，成功后通知执行者/观察者。单个与多个激活的释放走同一个原生提交逻辑。对提交前的同一份批次事实计算全部命中，再一次更新受影响的 Run，按激活返回各自的回执。插件停用及宿主强制释放复用同一提交，强制释放仍单独记录宿主 gate 已撤销、插件私有清理未确认。命令保持逐项回执的公开形状，从同一决定投影每个激活的真实取消归属。持久化续跑计划时，按同一规则把该计划实际释放的全部激活 ID 写入原字段 `released_activation_ids`。续跑仍限于 checkpoint 绑定的激活。新版继续读取旧计划，回退的旧版在原计划仍可执行时读取该字段，完成关联取消。两个方向都走原生结算入口。不同来源的草稿捕获时机和回调不在锁内重跑。新成本只是提交者读取这次受影响的事实以及在工具路径标明自身身份。删去调用方各自推算释放集的接线。避免在每个工具 outcome、每次检查权限或每条 UI 通知时重新扫描整段会话。[计划字段写入](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runs/continuations.py#L258) · [恢复时读取](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runs/continuations.py#L525) · [提交与取消](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/session_controls.py#L307) · [精确归属检查](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/session_controls.py#L617)

**下一条等待规则改哪里。** 若调整「多个等待并存时哪一个决定 Run 的主等待状态」，改 `core/tool_batch_transitions.primary_tool_wait` 和混合批次用例即可。活跃批次先由 `tool_batch_suspension` 排除 ready/running/resolving_input，冷恢复先将上个执行者留下的在途尝试归为可恢复委派或未知结果，二者再复用主等待投影。目前优先级依次为审批、子任务、用户回答。若改「释放时哪些问题归这个激活」，改会话控制提交内的纯归属/效果判定及其释放回归。两者都无需阅读命令解析、续跑插件、Files 或 SQLite。若产品改为「释放后只取消 Q、继续 S」，那会改变现有**整轮终止**契约，必须同时设计批次如何生成 Q 的反馈、在途 S 的结算以及崩溃恢复。接线可省，改变用户可见语义的成本要保留。[混合等待修复](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/core/tool_batch_transitions.py#L50) · [冷恢复归类](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/sessions/recovery.py#L355) · [释放前后两种时序的行为回归](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/plugins/test_builtin_plan.py#L669)

### 4.2 一次模型响应、一次能力借用、一次摘要

**当前调用链。** `RunModelRequests.execute` 做预算预检，`RunDriverExecution._capture_decision` 选择目录，锁内复核 epoch、Run、控制与 Agent 范围并保存既有绑定。请求按 Driver 可选的显式工具集合筛选定义并生成上下文，落请求及轮次再派发。Driver 暂存一个响应句柄。执行响应中的工具复用该轮选择。主动调用 `execute_tools` 会重新绑定。现有 `RunResources.bind_snapshot` 已经能替换并关闭前一租约，`RunCompletion` 在结算后释放资源。困难在于请求准备器要从闭包找 Driver，手动压缩要了解其资源表，而一个 Run ID 本身不能说明「这是否还是那次响应」。[请求顺序](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/models/requests.py#L130) · [捕获决策](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runs/execution.py#L251) · [资源所有者](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runtime/resources.py#L106)

**同一份模型工具清单，两种请求契约。** 以普通、已授权、可直接执行的 `Deploy` 为例。同一 Driver 第一次请求实际只发出 `[Deploy]`，模型返回两个格式正确、ID 不同的调用，依次为 `Deploy`、`Missing`。样本让 Driver 在拿到有效句柄时执行该响应，在整帧拒绝时捕获异常，然后都发起下一轮。两次首轮的有序工具定义逐值相等。

| 请求时 Driver 的意图 | 本轮执行与会话历史 | 真正发起下一轮时，模型看到什么 |
|---|---|---|
| 显式 `tools=("Deploy",)` | `RunModelRequests` 发现 `Missing` 在显式集合外，整帧报 `ModelOutputRejected(model_tool_not_selected)`，不创建可消费句柄。两个工具均未运行。关闭请求、清理 Draft、追加一条 `role=harness / tool-calls-rejected` 纠错事实。没有本帧的 assistant 工具调用消息或任何 tool_result | 保留原前缀并投影纠错正文，说明本帧零执行、不可用名 Missing、可用名 Deploy。被拒响应的正文、推理和诊断保存在纠错元数据，不作为 assistant 调用或工具结果送回模型 |
| 省略 `tools`（`None`），当时可见的也只有 Deploy | 模型边界接受可寻址的工具帧并返回句柄。Driver 消费后，原生批次逐项处理。Deploy 实际执行一次，Missing 返回该 Call 自己的 `UnknownTool`，没有对应处理器执行。会话保存包含两个调用的 assistant 消息及依原顺序的两条 tool_result，没有整帧纠错 | 原前缀后是原 assistant 工具调用帧、Deploy 的成功结果、Missing 的错误结果。若 Driver 放弃这份有效句柄，则走下表的放弃路径 |

**设计决定。** 工具定义是给 Provider 的数据，显式选择还表达 Driver 要求宿主执行的一条约束。保留现有可空 `request.tools` 到模型输出检查完成，`None`、显式空集和显式非空集均不得从投影后的工具清单反推。整帧拒绝发生在发句柄之前，已解析而查无工具的逐项错误归原生批次。默认 Driver 遇整帧拒绝后按预算请求下一轮，自定义 Driver 可自行结束或重试。两条路径均保留本次真实模型请求及其用量。该差异已由规格规定，不作为正确性修复。[整帧与逐项的契约](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/docs/specs/runtime.md#L306) · [显式选择的检查](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/models/requests.py#L291) · [提交纠错](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runs/drivers.py#L171) · [原生工具查找](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/tools/executor.py#L120)

**目标。** 让正在执行原生 Driver 操作的宿主保留一个当前响应槽，沿用现有的一次性 `response_id`。仅为已接受的响应建槽，把它与本次请求的选择及执行视图关联。执行段的 `RunResources` 是目录租约的唯一关闭者，槽只在本执行段里借用它。新操作先消费或作废旧槽才能换绑，原生操作继续串行。槽借用本次选定的工具视图，显式选择的整帧检查只在请求侧执行一次。无需给 SDK 或持久格式增加选择模式字段。摘要、Provider、Driver SDK 都拿不到 `RunResources`，也不能按 Run ID 查全部服务。为请求选取工具、请求提供方和提示素材的逻辑从 Driver 私有查找中移到绑定处，供「准备这一请求」和「准备维护摘要」直接使用。借用值在相邻调用内用完。需要穿过不使用它的中间层，说明操作仍放错了位置。

| 边界事件 | 谁仍有权用什么 | 结束条件、持久行为和错误归属 |
|---|---|---|
| 模型输出已通过请求级检查，Driver 尚未消费工具响应 | 当次响应槽保留一次消费权，宿主保留所选工具的定义和可调用版本。用户配置在这期间更新，后一次决策可见新版本 | 暂不创建工具尝试，也不向 canonical 历史发布一条悬空的 assistant 工具调用。请求、usage 和已发生的 Provider 调用各按原约定记录 |
| Driver 放弃响应 | 新模型请求或程序化工具操作先作废旧句柄，关闭未消费工具响应的请求头，再作自己的能力选择。Driver 自行结束时按终态提交关闭本轮，释放槽 | 旧句柄第二次消费失败，工具执行次数为零。已产生的模型用量照常结算。无工具响应可用匹配的 ID/文本选为最终答复，沿用原消息。放弃只结束该响应的工具消费权。默认 turn policy、终态 continuation、异步 observer 可能仍需要已绑定能力 |
| 接受响应并立即执行 | 宿主验证句柄、取走一次，原生批次接手 checkpoint、原始调用和来源。工具按本轮选集执行，准入仍检查当前权限、控制范围、gate | 发布后只保留相应的持久身份、结果和反馈。新程序化批次另作决策。已绑定旧工具组与「当前插件已停用」可以同时成立，后者可阻止进入处理函数 |
| 工具进入审批或问答等待 | 停驻前保存 Driver 身份/checkpoint、batch/call/attempt、审批或问题身份与调用的实现契约。停驻收尾释放该执行段的目录租约和执行权 | 恢复由宿主重新取得执行权，读取原调用、复核当前授权及所需原契约。动态组触发契约不匹配时给出 `ToolExecutionContractMismatch`，不找同名替代品。需要原 Driver 时走已有保留包/依赖的精确绑定 |
| 终态、取消、异常，或替换绑定 | 执行段所有者在替换或既有收尾点关闭其租约。按订阅实际取得独立绑定的 observer 自行排空。Driver、Provider 的窄绑定由各自调用收尾 | 在产生终态的路径上先完成依赖该视图的策略/观察分发，再释放。回调可以被 gate 拒绝。运行只有一个地方负责关这份目录租约，停驻不能靠保活 worker 来恢复 |

现有整目录 `acquire` 会持有全部相关代次与工具组。这个成本确实存在。第一步维持现有引用计数，只消除错误的跨用例传播。逻辑作废一个响应句柄并不意味着目录里的每个对象当场可释放。若大目录下旧代次排空成为可测问题，再比较按实际消费种类缩小租约的吞吐和恢复行为。给每个工具、每段提示和每个等待先造一套租约会增加多处释放责任。[Driver 的放弃与消费](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runs/drivers.py#L189) · [关闭响应](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runs/lifecycle.py#L365) · [请求与显式批次](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runs/execution.py#L355) · [终态收尾](../../../ouro/application/runs/completion.py) · [观察绑定](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runtime/service.py#L563) · [目录引用](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/plugins/catalog/snapshot.py#L201)

**拿 `986ff19` 再做一次。** 今天手动 `compact` 要建维护 Run、拿执行锁、选会话模型、绑定目录与 Agent、取工具定义、找策略、准备 personal/Skill 提示。随后压缩器再经 `providers_for_run` 取系统提示，内置摘要按模型取媒体。自动路径已经有 `PreparedContext` 却和手动入口用不同方法取得素材。若只把这些参数塞进「本轮决策」，维护者还是要回到两个入口确认组成。[手动入口](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runtime/service.py#L1635) · [聊天准备](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runtime/service.py#L2069) · [手动读取](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/context/preparation.py#L444) · [策略与材料](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/context/compaction.py#L453)

目标把**准备一次会话前缀**做成现有 context 模块的具体操作。输入是会话与本次绑定所允许的请求素材。在绑定和准备相邻处选好 workspace、personal/Agent/Skill 指令、已激活且有序的 system prompt providers 和本次可见工具定义。前缀产物是可直接用于请求的系统内容及有序工具定义。完整历史帧、压缩位置、文件读取与实际模型投影另有归属。自动摘要直接复用此轮已准备前缀和历史视图。手动维护入口只负责锁、维护 Run、主动取消和成果结算，一次调用上下文用例按当前绑定准备前缀并选历史。具体放置上，选择工具和作用域的现有逻辑归执行资源绑定处，共同的前缀组装放在 `ContextPreparationService`。模型路径在相邻调用处交付已选素材。手动用例在维护 Run 的作用域内取同一类只读素材，一次交给组装操作，再复用原压缩器。前缀产物里没有注册表、释放函数或反查服务的 ID。手动用例不消费 steer，不执行聊天观察提供方，不创建模型工具响应或推进委派。自动与手动在相同输入和工具选择下应得相同前缀。先后两次请求之间用户更新目录或提示，应当分别生效。

内置 LLM 摘要策略按所选主/备用摘要路由投影原始帧、媒体及预算，普通插件仍只收 SDK 定义的 `CompactionRequest`。维护 Run 持有这次绑定到前缀求值、实际策略调用及收尾，摘要产物只保存既有记录和引用。错误、取消或切换备用策略也由当前维护用例结算，不让前缀对象承担 close。保留一个本地的内置策略分支直至存在第二个确实需要同类绑定的策略。**下一次改变 Skill 在摘要前缀中的位置，只读上下文的前缀组装和两种入口的协议样本。改变摘要模型的媒体投影，只读摘要适配和相应 codec。** 两者都无需改 Driver、Supervisor、插件生命周期或 Runtime 构造参数。代价是维护一次前缀选择的顺序与有效期，并保留会话聊天和维护摘要各自的副作用边界。[路由与媒体](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/context/summary.py#L107) · [自动前缀对照](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/application/test_compaction.py#L417) · [手动压缩不加消息](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/application/test_compaction.py#L1303)

### 4.3 父子任务的推进、确认与重启

**三个决定的所有者不同。** Supervisor 分配执行容量。Agent 委派拥有父 Call 与指定子 Run 的关联及结果投递。父 Run 的原生批次用例拥有该 Call 的尝试、等待解除和正式反馈。子任务的终态、委派根的 result、父调用的原始 outcome、父会话的正式反馈、委派的 delivered 是不同的持久事实。任何一个进程内 future 都不能替它们作证。保留这组边界，重画的是 Agent 内部在线与恢复入口对这些事实的解释。[同步绑定](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/service.py#L657) · [提交子作业](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/service.py#L760) · [父方解除等待](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runs/interactions.py#L267)

1. **容量为 1。** 以原 spawn 请求及父 Run/batch/Call 身份建立或核对委派，分配并持久绑定 child 身份与同步等待，然后提交同一预备子作业。父执行者只等提交回执。原生批次持久停驻，`wait_parked` 确认原等待已写入才登记等待者，Driver 交还执行段和名额。Supervisor 的唯一 worker 因此可以运行子任务。等待者在名额之外观察。父需要执行时重新排现有作业，继续受同一容量限制。子若自己等审批也可交还名额。[父等待交接](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/service.py#L300) · [单名额回归](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/application/test_agents.py#L3120)
2. **子很快完成。** 同一单名额宿主里子执行在父让出名额之后。完成仍可能早于等待者开始观察。另一个宿主或重启后的子也可能已完成。Agent 读取指定 child Run 的终态和结果引用，按委派修订写 result，再按原父 attempt 留存一次 outcome。等待者先订阅再读事实，已持久停驻且未解决才请求父恢复。通知只是促使重读，不能作为「结果刚发生」的唯一信号。并行兄弟可能让**父反馈晚于某一个子完成**，不得抢先标为 delivered。[子结果和原始 outcome](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/service.py#L1724) · [订阅与复读](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/service.py#L2051)
3. **父消费及确认。** 父在原生执行权下匹配等待，消费原 attempt 的 outcome，随批次发布正式反馈。对同一待确认的 `resume_waiter` 结果，Agent 点读原父 Call 与正式消息骨架：委派与 child Run 匹配，等待以 `condition_met` 解除，Call 有 `result_message_id` 和 `outcome_attempt`，消息的 `outcome_ref` 指向相同的 Run/batch/Call 与该 attempt。凭据齐全时这笔投递已经送达，按对应 child/delivery 与修订补写 `delivered`，无须等父模型完成。`delivered` 在这里表示结果已进入父 Agent 的会话。父 Agent 结合用户目标判断结果是否足够，并决定完成任务、继续工作或请求澄清。父进入终态后必须再读一次凭据，不能沿用终态之前读到的「尚未发布」。父状态只决定还能否推进父执行。[同步送达规格](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/docs/specs/subagents.md#L536) · [确认凭据](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/service.py#L2252) · [写确认](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/service.py#L2341)

**排队身份与执行权限。** 预留的 child Run ID 提供关联和去重的目标，不能证明调度调用已成功、原进程仍在持锁、首次运行已经提交或父方仍授权。显式重试从 `spawn_agent` 进入。仅重新打开父会话从定向恢复进入。下表按入口列出各自允许的动作。两者都不需要新增持久化「启动许可」。[Spawn 提交协议](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/docs/specs/subagents.md#L438) · [定向恢复规格](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/docs/specs/subagents.md#L905)

| 入口与持久事实 | 有权做的动作和完成依据 |
|---|---|
| 原请求显式重试，先前提交回执丢失 | 按 request_id 核对原请求的父方、任务、模式、资源及冻结委派。同一身份改变输入则拒绝。重新核对父 epoch、取消和活动资格。模型请求还须属于当前批次的原 SpawnAgent Call，正 attempt 有持久 start 且实参与原调用相符。符合现行条件的 Host 请求也可由正常 completed 的父 Run 发起。[身份与授权](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/service.py#L588) · [重试比对](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/service.py#L686) |
| 上述重试通过授权，已定位原 child | 若 `spawn_state=submitted`，即使 child 仍 queued 也只返回原关联视图。若 child 已离开 queued，按现有事实补提交状态/结算。仅尚需提交且原 child 仍 queued，才能在准备资源后再验父授权，调用 `submit_prepared`。Supervisor 核对它仍是该 Session 的活动 queued Run，检查已有 job、取得执行预留并再读一遍。原 owner 仍在时不能并行启动。首次 running 提交还在父→子锁序下核对撤销。回执丢失本身不能证明前次失败。[提交分支](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/service.py#L760) · [预留与复核](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/supervisor.py#L471) · [首次启动](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/runs/lifecycle.py#L217) |
| 第二天仅打开父会话，同一 queued child | 只在目标根范围恢复会话、核对真实父子归属、补可证明的关联/结果，重建已有的投递或等待。此入口不调用 `submit_prepared` 重派原 child。活 owner 留给原执行者。无 live 锁且没有匹配预留输入的中断 queued Run 按普通规则可转为 `recoverable`。已有预留输入按原生队列规则保留。对账可以按唯一归属补 `spawn_state=submitted`，这并不证明 Provider 跑过。此后继续/重试须有相应的显式意图和当前资格。[定向恢复入口](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/service.py#L1423) · [queued 的冷恢复判定](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/sessions/recovery.py#L139) · [委派对账](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/recovery.py#L309) |
| child 已终态，委派 result 或父 attempt 的 outcome 尚缺 | 从原 child 生成缺失 result，只为匹配父等待补缺失 outcome。已有条目复用，不再 spawn、调用子模型或重做工具副作用 |
| result/outcome 已写、父尚未恢复 | 目标根重开时核对原等待。父仍活动、已停驻且该等待未解除时，才按原 Call 安排父恢复。已有执行者则观察。恢复已存的结果不会重新提交原 child。父仍活动、等待已解除而兄弟尚未发帧时，保持 pending 并观察原批次，不再次解除同一等待 |
| 父的正式工具反馈已发布，写 delivered 前退出，重开时父已终止 | 先点读并核准上述正式凭据。匹配时只补原 delivery 的确认，父已 completed 或后来 aborted/failed 均不能抹去已发布的事实。零次父恢复、零次子提交、零条新结果消息。重复对账仍是一笔确认 |
| 父先终止，始终没有匹配的正式工具结果 | 终态后复读仍无凭据，本例原本 pending 的同步投递保持 pending。已有子 result、原始 outcome、已解除但未发布的等待，或已发布的 unknown/interrupted 反馈均不足以写 delivered。保留已有观察和现行中断/诊断，不恢复终态父、不补造帧。历史撤回或归属不一致时同样不得凭猜测确认。[中断后的迟到观察](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/application/test_agent_call_identity.py#L626) |
| 已确认后重复观察 / 后续子 Run 产生了新结果 | 同一 delivery 即返回。新的子 Run 使用自己的结果身份和投递策略。第一次同步结果解原等待，后继结果按现行父状态决定是否进入后续输入或保留待处理。异步投递以 delivery ID 作为队列身份，不与同步确认共用成功条件 |

**目标改法。** 在现有 `application/agents` 内合并「检查这个委派现在还缺哪一步」的具体操作。观察到子终态、父等待安装完成、打开目标根恢复，三者只共享结果交付的判定。原 spawn 的授权与提交仍只在显式派遣用例。依据现有 durable facts 决定补结果、排父恢复、等待原生发布或补确认。写入时由相应所有者在自己的锁内重读并使用同一身份。现有 `_settle_observed_result` 已能从正式帧补确认，`_schedule_agent_wait_result` 会先补 outcome，`reconcile_root` 已能重设等待。保留这些能力，删除多个入口各自判定 pending/可恢复/已发布的分支。无需另建跨会话事务、消息总线、持久队列或轮询全库，也不承诺能自动重做缺少结果凭据的外部效果。已 start 但结果不明沿用 `unknown_outcome`。[已实现的确认补偿](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/service.py#L1680) · [单根恢复](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/service.py#L1488) · [冷进程工具结果](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/application/test_tool_process_boundaries.py#L233)

**改动落点。** 下次改「同步结果何时算已接收」，从 Agent 的确认条件与父正式帧凭据入手，免读 worker/FIFO、模型请求、通用工具执行器和两后端。下次改「哪个子后继可替换父方结果」，在委派的后继资格与恢复匹配处分清三种输入——已预留的 `prospective_run_id`、消费排队输入时建立的后继、显式继续建立的后继。复用根锁内的复核、子提交与绑定次序，崩溃用已存子事实补绑。必要代价是跨两个会话按身份点读与条件写。把它压成一个永久 Future 会同时丢失单名额进度和重启后的确认依据。[后继绑定](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/service.py#L1097) · [恢复匹配](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/application/agents/recovery.py#L134) · [跨进程后继回归](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/application/test_agent_follow_up_commit.py#L174)

### 4.4 插件的共同发布规则与三种不能合并的生命周期

保留有版本的原生扩展点、Manifest 3、Plugin API 8.0.0、worker 5.0、既有贡献身份及恢复契约。声明式加载、完全信任的本地进程内 Python、worker 的进程与协议隔离继续各司其职。worker 与 Host 共用本地用户的 OS 权限。插件可提供内容、实现、自己的状态提议、声明允许的元数据。宿主控制身份归属、校验、依赖选择、失败语义、能见时刻、调用准入和资源退役。一个插件不能自行给核心增加任意持久等待状态。[插件规格](../../specs/plugins.md) · [开发与信任模型](../../development/plugin-development.md)

**三者真正共有的规则。** 宿主在准备候选时核对声明和实际实现、规范身份、owner、契约及适用的冲突，按代次作依赖检查和条件发布。能被新请求选择的条目只从已发布目录读取。装载失败、发布冲突、调用中被撤销及已发布后资源启动失败应分别给出相应诊断。发布者切换宿主基线与插件视图的决定只有一个。动态工具组可以在有效代次内再次发布，后台服务的启动状态则由资源所有者维护。三者无需共同实现一套 start/publish/stop 接口。[代次发布](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/plugins/lifecycle/runtime.py#L1004) · [候选失败与发布后处理](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/plugins/lifecycle/runtime.py#L1241)

| 扩展 | 插件能决定 | 宿主必须保证 | 长期所有者及终点 |
|---|---|---|---|
| 系统提示提供方 | 给定 workspace 返回提示片段，声明支持的优先级、控制激活条件和失败模式 | 按所选请求视图和当前约定筛选，稳定排序，执行 `omit/block`，只进入系统前缀，不作为会话观察写历史。提供方不能决定是否消费 steer 或自行重写保留帧 | 注册随代次发布。一次求值在请求准备时完成。无需服务实例、后台调度或自己的热发布协议。[有序回调](../../../ouro/core/request_providers.py) · [系统提示](../../../ouro/core/system_prompts.py) |
| 动态工具组 | 在声明的范围内发布/撤回一整组工具，声明代表行为语义的 revision，实现 call/resume | 只允许当前代次和有效可写作用域发布，校验整组、冲突与策略，原子切换目录指针与组登记。旧 registration 的 close 不能撤掉新版本。旧决策保留旧 schema/处理器。插件停用阻止再次进入。审批重启匹配持久执行契约 | 组版本独立于插件代次。替换后旧组等最后一份相关租约释放。进程内 registration ID 只区分单次发布。与生命周期变更可能彼此等待时立即拒绝重入。[组版本](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/plugins/tool_groups.py#L24) · [代次内更新](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/plugins/lifecycle/runtime.py#L1431) |
| 后台服务 | 声明 host/home scope，提供 start/stop 和实际工作 | host 按已激活 Host 启动，home 仅在持有 TaskScheduler owner 锁的 Host 启动。按依赖顺序交接，先尝试停旧再开新。旧实例未停净时阻止重叠、报告降级并保留清理归属。目录发布成功与新服务健康是两个可独立观察的结果 | 宿主代次和 home 锁拥有服务寿命，停止顺序、失败重试及关停由资源路径负责。模型租约不能延长 home 所有权，模型目录也无需提供服务实例。[资源启停](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/plugins/lifecycle/generation.py#L109) · [交接与降级](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/plugins/lifecycle/runtime.py#L1615) · [双 Host 回归](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/plugins/test_worker_home_services.py#L55) |

**两种相距很远的扩展怎样接入。**

- **重走 `02a870f`，新增「只供系统前缀使用的提示提供方」。** 真正需要改的是 Manifest/SDK 及适用的 worker 消息、输入/返回值和错误的适配、请求准备消费点，以及要迁出的旧观察提供方。宿主对这一类增加一项有类型的准备/投影登记，复用 `OrderedProviderRegistry`。今后同类普通条目的 owner、身份集合、可选缺失诊断、目录索引从**已准备条目**派生。删去在 prepared/targets 同名反射、租约转发和生命周期循环各补一次字段的要求。具体消费者继续看有类型的请求视图。新增一个已支持种类的提示插件，只改插件包。
- **让一个 worker 后台服务在同一 home 的两个 Host 间接班。** 若只新增这个服务，写 scope、start/stop、插件自身测试，用现有 home 契约，核心零改动。若从仅支持 host 的系统第一次引入 home 语义，必须改 Manifest/契约、持锁 Host 的取得与释放处、旧实例退出/新实例启动的交接、worker 故障和双 Host 测试。已有 start/stop 足够时 worker 无须增加消息种类。无需给模型决策、目录租约和所有普通贡献各加一个「home service」属性。类似地，首次支持动态工具组必须改目录原子替换、保留旧版本、worker 发布/释放和工具恢复契约，这些都是产品能力本身的成本。[home 归属](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/plugins/lifecycle/runtime.py#L287) · [有序交接回归](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/plugins/test_plugin_system.py#L3892) · [工具组版本与迟到 close](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/plugins/test_tool_groups.py#L164)

**落地限度。** 在已有 inventory 内收拢普通注册类条目的准备、身份及投影，首先用 system prompt/context 两类验证。保留 SDK 的具名类型和实际消费 API，删除宿主内部重复登记，不开放字符串服务定位器。后台服务保留 generation 的专门资源集合，动态组保留 endpoint 和版本对象，MCP、服务导出和保留 Driver 按自己的协议接入。封闭的原生种类清单是可审查的 API 成本。若压缩一种字段要新建通吃对象、枚举一排例外或让普通消费者做动态类型判断，就保留其具名字段。是否完成用「再添一个普通回调须改哪些模块」判定，不能以 16 种是否全部搬进同一个容器判定。

## 5. 实施顺序、兼容与回退

**实施顺序由依赖决定。** 请求头修复独立。所有权修复是声称「旧选择内容稳定」的前提。先在现有控制提交者内独立修复双释放遗漏，再迁三个来源的共同解释，再验证模型响应/摘要和父子恢复两条路径。最后只在已有调用者已经简化的位置收尾装配与普通插件登记。控制和委派共享原生 Call 事实，不共享一台新的状态机。

| 阶段 | 交付切片与退出的旧路径 | 出口与回退 |
|---|---|---|
| 0 · 固定可观察契约 | 用基线分别生成 Files/SQLite home 副本，留存旧记录、CLI/Host 输出、已接受的命令输入、待批准动态工具、同步父子结果、自动/手动摘要 wire 样本。记录正常、等待和恢复三种路径的 I/O 及外部调用次数 | 旧版可重开样本。声明、进程内、worker 和裸 Runtime 各有正常入口。重用已有 fixture，无需新增常驻设施 |
| 1a / 1b · P0，可独立发布 | 1a 统一「无指针」与「有指针但目标损坏」的后端语义。1b 在原生工具注册和 owner 替换边界隔离嵌套可变定义，覆盖宿主/MCP/插件投影。分别留最小回归 | 相关损坏提交在两后端均失败且无部分写。注册源与公开读者均不能改写已发布内容，显式替换才影响新决策。各自单独回退，优化性免校验可晚做 |
| 1c · P0，多激活取消遗漏，可独立发布 | 保留现有输入和回执形状。在控制提交者中锁内读取同一原始批次，算完全部匹配后一次构建各 Call 取消、逐项回执与 Run 终态。直接修复新发生的释放操作，无须迁移历史或修改两后端 | 两后端均按 4.1 运行 A/B 同批双释放，交换激活及提议顺序。两个问题分别带自己的错误，两个回执指向同一 Run，始终只有一次中止。后续阶段 2 回退仍保留此项已修行为 |
| 2 · P1，控制释放与等待 | 同一会话写边界一次切换命令、工具、续跑的释放效果计算。沿用原续跑计划格式。保留既有 stage 回调、来源特有的接受条件、活跃与冷恢复各自的前置步骤。删除来源传给提交者的三套释放接线 | 同一事实从三个合法来源提交得到同一释放效果。沿用 1c 的双释放契约，再验自释放、无归属兄弟和运行中由原 owner 收尾。用新版写入含有效释放的待结算计划，在回退版本打开副本，核对旧版按 `released_activation_ids` 取消对应工作，重放无重复取消。写失败无成功通知。回退整个提交解释者及三个调用点，始终只有一个写者 |
| 3 · P1，模型绑定与前缀 | 先实现并对照一次前缀准备，再把默认和插件 Driver 的模型响应、程序化批次、停驻释放作为一条消费链切换。手动摘要接上同一个前缀操作。移除准备器反查 Driver、逐项查工具和策略的接线。原持久 checkpoint 与 SDK 不变 | 在返回响应句柄前保留显式集合与 None。用同一份发送清单和同一混合回复对比，显式路径整帧拒绝、合法工具执行 0 次，默认清单路径消费后逐项结算、合法工具执行 1 次。对比下一请求及持久消息，再验证有效句柄一次消费/作废、等待释放与恢复契约。同一输入的前缀、媒体与费用归属一致。可独立回退前缀组装。响应所有权沿整条路径回退，不能存在两处 close 权 |
| 4 · P1，同步委派的交接 | 先用相同 queued 事实分别从显式重试与打开父会话进入，再迁委派的结果对账。重试保留原请求授权和 Supervisor 预留。在线观察、等待者、单根恢复共用父正式反馈的确认条件。保留异步队列及已有后继资格 | 显式重试仅在原授权、提交阶段和执行权均允许时重新提交同一 Run。普通重开对原 child 的新提交数为零。父正式帧已发再终止只补 delivered，父先终止且无帧则不确认。两者均不重跑子任务。覆盖单名额与同批兄弟，整条结果对账路径可回退 |
| 5 · P1，收尾启动与宿主装配 | 以已受理输入启动为第一条纵向切片，把 `_start_inputs` 和锁内 `start/enqueue` 的业务部分合回具体用例。再整理显式继续和向 FIFO 交接。保留前台通知和回执的实际边界，移除 Runtime 的内部找服务路径 | 裸 Runtime、从既有 Runtime 建 Host、正常本地 Host 都可走同一原生用例，空闲预留和并发重试仍只消费一次。逐入口回退。无需为每个仍属于单一用例的私有函数建立新包 |
| 6 · P2，普通贡献去重复 | 先切两个普通提供方的准备/身份/投影，再决定其他共享规则的注册是否迁入。同一代次一次发布，只对纯内存投影做离线对照。工具组和服务继续专门管理 | 新增普通请求能力不改启停/CAS/退役循环。旧组仍能服务已接受决策，home 交接保持有序。可回退普通条目表示，禁止为了对照启动两份插件。Agent 工具意图信封及本地维护拆包留到对应功能确有变化时 |

**数据和发布。** 每阶段用旧写新读、新写同代旧读的独立副本，从正常入口继续或得到现行明确拒绝。更早发行版用正式 `ouro-upgrade`。数据升级、离线导入导出、公开 CLI/JSON、SDK/wire、审批与 Driver 绑定都属于验收面。目标阶段没有更改 canonical 格式的需要。回退先停止受理并按原顺序关闭宿主，再以兼容程序打开当前数据。保留新接收的输入和已发生的外部效果，不用旧库副本覆盖线上 home。若实际实现确需新布局或不兼容协议，单独评估版本与迁移。[升级规格](../../specs/data-upgrade.md) · [历史版本验收记录](2026-12-04-core-architecture-refactoring.md) · [关停顺序](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/local_application.py#L418)

## 6. 产品约束与验证方法

| 约束 | 可验证的结果 |
|---|---|
| 1. 本地优先 | 单机 Files/SQLite 和现有 home 锁即可完成。断网使用 FauxProvider 完成受理、执行、停驻和重开。只读查询和离线配置不启动执行引擎或 worker |
| 2. 稳定且有力的插件系统 | 旧 Manifest/SDK/wire 样本原样加载。用 4.4 三种寿命实测启用、热换、撤销、候选失败、host/home 交接与关停。已有种类的新插件仅改插件包 |
| 3. 轻量核心、职责清晰 | 系统提示没有服务实例，后台服务没有模型租约，业务插件没有持久提交权。每次真实会话操作只有一处提交解释，普通 token 流没有额外的存储往返 |
| 4. 长期可演进 | 评审下个同类需求时对照第 7 节的入口与免改模块，若又要跨相邻所有者传递未使用的参数，重新合并操作。领域规则可用现有记录在无外部依赖时独测 |
| 5. 人类可理解 | 一个具体身份回答一个问题——输入是否受理、谁拥有执行、哪个 Call 在等、哪份选择有效、什么事实证明送达。新维护者从正常入口能指出唯一的提交者和释放者 |
| 6. 功能、契约、数据、性能 | 对照两种后端的公开结果、事件顺序、尝试和消息身份、审批/取消/续跑失败语义及已有旧数据。同时测下列关键路径。可写别名、悬空请求头和多激活释放遗漏按阶段 1a–1c 修正 |
| 7. 克制抽象与防御 | 新增长期成本限于响应槽的选择关联、局部前缀产物、委派的事实判定和普通贡献的登记。沿用锁、RunResources、SessionCommit、ToolCallIdentity 和代次版本。去掉回查、重复规则和转发，保留跨进程复核、授权与真实事务的回调 |

### 关键路径如何量

先验收职责边界和用户可见行为，再用下列已有基准对照关键路径。在同机、同数据和同负载下比较，Files 与 SQLite 分开测。重点看稳定请求是否多做整份工具目录或消息的复制、是否扩大历史读取范围，以及一次业务动作是否发生重复提交。

| 负载 | 行为与工作量门槛 | 时间与资源观察 |
|---|---|---|
| 两会话竞争容量，普通受理、已预留子 Run、恢复后交互 | 同一身份只消费一次。成功、拒绝、取消路径不增加逻辑持久提交和不必要的会话头读取，后继不抢占其他会话。无启动全库扫描 | 受理 P50/P95、输入到模型首片、释放锁后推进延迟。比较存储线程工作量与事件循环延迟。[会话管线](../../../dev/benchmarks/session_pipeline.py) · [已有的受理计数样本](2026-12-08-session-dispatch.md) |
| 稳定目录、单组更新、冷启和关闭多个插件 | 分开统计发布与取租约。无变更时重投影次数为零。完成投影优化后，发布一个已准备分组时无关工具定义再校验次数为零。保留必要的全目录冲突判断 | 目录构建、取得租约、旧代次排空的 P50/P95 和峰值内存、进程数。测试时区分结构共享、归属索引、实际 Schema 检查三种成本。[插件规模](../../../dev/benchmarks/plugin_scale.py) · [生命周期](../../../dev/benchmarks/plugin_lifecycle.py) |
| 普通聊天、媒体、自动/手动摘要、串并行工具、审批恢复 | 模型请求数量、工具实际执行数、usage 结算、点读及完整历史物化不得因转交决策而增加。正常请求仍按所选历史后缀读取 | 测量上下文准备、首片、批次结算、P95 与峰值内存。流式内容顺序、固定 FIFO 和可取消性同时核对。[压缩基准](../../../dev/benchmarks/compaction_boundaries.py) · [工具管线](../../../dev/benchmarks/tool_call_pipeline.py) · [运行资源](../../../dev/benchmarks/run_resources.py) |

耗时或内存出现明显回退时，先核对相同负载下的复制量、读取范围和提交次数，再定位差异。性能判定沿用仓库现有规格。[性能规格](../../specs/performance.md) · [基准说明](../../../dev/benchmarks/README.md)

## 7. 下一次需求的验收与待确认项

以下按行为不变的同类需求评估。若需求本身改变外部契约，相关业务和协议测试自然要一起修改。免读、免改指实现该变化所需的产品源码，跨边界的行为回归仍应运行。

| 下一次需求 | 维护者从哪里读和改 | 可免读、免改 | 为此承担的成本 / 验收观察 |
|---|---|---|---|
| 调整主等待优先级，或修改激活释放的匹配规则 | 前者在批次主等待投影，后者在会话控制提交的释放判定 | 命令、续跑插件、后端、Host 解析 | 保留活跃/冷恢复两种输入语义。混合 ready、等待及部分结果时不提前停驻或重复通知 |
| 同一停驻批次的两个问题分别归 A、B，一次命令释放二者 | 会话控制提交的取消计算与命令回执投影 | 工具实现、续跑策略和两个存储适配器 | Files/SQLite 均断言两个激活移除、两个 Call 分别 `aborted / SessionControlReleased` 且 controller/activation 各自正确。两个 changed 回执均指向同一 Run。Run/batch 为 aborted，Session idle、无活动 Run，只有一个 `run_aborted`。换序不变，自行结算的 Call 仍被排除 |
| Driver 舍弃带工具的响应，或审批期间替换动态组 | 原生 Driver 一次性响应槽及原生审批恢复契约 | 手动摘要、后台服务、Supervisor、两个存储适配 | 核对作废后旧句柄失败、零工具副作用。有效响应只消费一次。停驻租约归零。新版本不得冒充原契约 |
| 两次首轮工具定义相等，回复均为 Deploy + Missing | 请求的显式选择检查与原生逐 Call 执行 | 插件装载、摘要、两后端 | 先断言两次 Provider 实收定义逐值相同。显式 `[Deploy]` 抛 `ModelOutputRejected(model_tool_not_selected)`，无句柄，handler 0 次，历史与下一请求各见一条纠错，无调用帧/结果。`None` 时取句柄执行，Deploy handler 1 次，历史与下一请求均含原 assistant 调用帧及按序的成功结果、UnknownTool，无纠错。两次请求均正常结算用量 |
| 修改共同的摘要前缀，或修改摘要路由的媒体能力 | 前缀组装，或摘要适配与媒体 codec | Runtime 构造器、Driver、委派、插件装载 | 相同输入的系统前缀/有序工具相同，自动路径没有二次观察或全历史加载，手动路径没有额外会话消息，费用记入对应请求 |
| queued 子 Run 的提交回执丢失 | 显式 spawn 重试的授权、预备提交，与打开根会话的对账入口 | 模型工具校验、目录、后端格式 | 同一原请求且授权有效、上次提交未完成、无执行 owner，可重提同一 Run，产生至多一次有效首次启动。若已 submitted 且原请求仍获授权则返原视图，即使仍 queued 也零重提。改任务、撤销授权或有竞争 owner 时零新增执行。仅打开父会话始终对原 child 零重提，核对原身份和适用的恢复状态 |
| 确认同步 join，分别在正式父反馈发布前、发布后终止父 Run | 委派确认操作点读原 Call 和消息凭据 | 通用 executor、模型、FIFO、后端物理写法 | 对开始时 pending 的同一 delivery，已发匹配帧时，重开补 delivered，再开不重发。未发匹配帧时，重开仍未送达，即使已有子 result/原始 outcome 或未知反馈。两例都不唤醒终态父、不重提子任务、不添加正式反馈 |
| 新增 workspace 提示提供方，或新建 home 后台服务 | 都只改该插件。新增一种原生能力时看 4.4 的实际协议/消费点 | 现存种类不改框架。新增普通注册不动资源交接。新增 home 服务不动模型目录 | 升级插件后旧已选请求遵循既有 gate。两个 Host 的 home 服务单 owner，有序停启和失败诊断 |
| 增加最近请求预览，或调整子后继可替换资格 | 分别从既有会话查询/显示和委派后继资格入手 | 前者免改提交/执行。后者免改模型/FIFO/工具 SDK | 只读不推进，后继在并发 Host 下仍由原输入唯一认领。[TUI 查询](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/ouro/tui/controller.py#L1997) · [后继回归](../../../tests/application/test_agent_follow_up_commit.py) |

**二审基线。** 重新沿三个控制生产者、模型 Driver、手动压缩、三类插件和父子恢复的源码与规格走读。选跑现有回归 **27 个参数化用例，全部通过**，覆盖 Plan 控制释放在停驻前/后、同批其他工具可执行、续跑计划重放、动态工具选择及审批重启、等待期释放资源、摘要前缀和配置更新、服务交接、同步子任务让出 worker 及父模型尚在执行时确认送达。另外在两个独立临时 Files home 中用进程内 Driver 接收有效工具响应，分别选择直接结束和再发一次模型请求。两次均 completed，分别产生 1/2 轮模型请求，各有 0 次工具执行、0 条包含工具调用或结果的会话消息，最终请求头已关闭、目录租约为 0。首轮两项 P0 实验见第 2 节。这些结果描述现行基线。二审未执行新设计、全量测试、全部掉电切点或性能基准。[等待资源回归](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/application/test_run_resources.py#L258) · [动态组恢复](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/application/test_dynamic_tool_groups.py#L93) · [同步确认](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/application/test_agents.py#L3234)

**三审实证。** 混合工具样本使用两个独立 Files home、同一进程内 Driver 和记录请求的 FauxProvider。对比了首轮定义、真正进入的处理器、落盘消息与下一轮 Provider 收到的消息，结果见 4.2。多激活样本从预置的停驻批次进入真实命令提交，Files 和 SQLite 各做两种激活顺序，四次均随原激活顺序遗漏后一个问题，见 4.1。

委派方面，在临时 Files home 中制造调度提交失败后的 `failed/queued`，打开父会话得到同一 child Run 的 `recoverable`（来源 queued），新子提交为零。另在两个后端各拦下同步送达确认，让父正常完成，关闭宿主，再用新宿主打开同一 home。两次均从 `completed + pending + 有正式凭据` 收敛为 `completed + delivered`，原消息 ID 不变，父恢复/子提交均为零，外部子执行记录各一条。这里模拟的是遗漏确认写入后的重开，未强杀进程。另选跑显式重试、父授权撤销、定向恢复和父先终止后收到子结果等现有回归，共 **12 个用例通过**。性能与全量套件未在本轮重测。[相同 queued Run 显式重提](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/application/test_agents.py#L1388) · [提交前复核父授权](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/application/test_agent_call_identity.py#L158) · [父先终止的反例](https://github.com/djsaber/OURO/blob/61f75b18136f843d8fcecded494b8299ee5338e0/tests/application/test_agent_call_identity.py#L626)

| 待确认或实施门槛 | 能决定取舍的验证 |
|---|---|
| 实施时的中断与并发回归 | 保留单激活加就绪兄弟的 live/parked 用例，新增 1c 双激活命令的回归。分别在委派 result 写入、父 outcome 写入、父正式反馈写入后切断进程。以第 4.3 节按入口与正式凭据的判定为预期，同时计数子提交、有效首次启动、父恢复、正式帧和 delivered。补确认样本已验证重开，真实进程中断仍是实施验收项 |
| 仓库外嵌入者及更早 home 的支持面 | 以文档中的 Runtime、Supervisor、ToolExecutor 和 SDK 为起点，对已知嵌入方及可取得的脱敏旧 home 做副本重开和旧入口冒烟。保留有消费者的薄转发。原生独立 executor 的 `control_requested` 契约照旧 |
| 工具定义的只读表示与租约粒度 | 用现有 Provider codec、JSON Schema 和 worker 同值往返验证嵌套内容隔离。分别测稳定请求、单组发布、旧组排空与峰值内存。只有整目录保留造成可测成本，才缩小底层租约 |
| 损坏历史和审批行为 | 悬空/错归属/错用途的最近头由两后端对**依赖它的提交**给出同类失败，合法无头结算照旧。确认手工修复入口与诊断。对不可恢复的旧工具或 Driver 继续给出准确拒绝。验收以可恢复事实和零额外执行为准 |

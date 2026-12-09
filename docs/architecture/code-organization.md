# 代码组织与扩展边界

配套约束：[架构总览](README.md)、[编码准则](../development/coding-guidelines.zh-CN.md)、[依赖测试](../../tests/architecture/test_boundaries.py)。

OURO 的主包与升级包位于仓库根目录下的 `ouro/` 与 `ouro_upgrade/`；主题扩展具有独立的
`packages/tui-themes/` 发行边界。主包按领域分层，各领域内部按实际能力和状态所有权组织。
目录不规定统一的服务模板，也不承担运行时注册或自动发现职责。

`SessionCommit.context_source_ids` 指定需要核实的压缩与消息身份。`current_request_source` 确定提交需要按 ID 读取请求头、读取最近普通请求头，或跳过读取。Files 与 SQLite 在原生事务内取数，Files 的历史裁剪还使用请求头恢复流日志。

## 应用用例与运行所有权

本地组合根直接向 Host 提供会话、资源与模型用例。`SessionModels` 解析路由、推理能力和会话的下一次请求绑定。
自动任务持有配置验证所需的模型解析函数，派发协调器分别取得 Run 命令和状态查询。
执行中的会话与草稿共享同一组路由及推理规则。

`application` 聚合应用能力，Host 从这里取得用例和视图。`local_application.py` 选择具体实现，
装配共享服务并拥有整体关闭顺序；Core 的领域记录、端口和运行语义保持独立。

| 位置 | 职责与边界 |
|---|---|
| `application/contracts/` | Host 使用的请求、结果与视图；引用既有领域声明，不引用应用服务、Host 或具体存储后端 |
| `application/agents/`、`tasks/` | Agent 派遣及结果交付、自动任务领取及执行；复用原生 Session/Run |
| `application/sessions/` | 会话用例、历史、编辑和恢复 |
| `application/runs/` | 持久 Run 转换、执行所有权、续接及恢复，`execution.py` 装配每次 Driver 调用的原生模型与工具操作 |
| `application/runtime/` | Runtime 编排、环境和 RunResources；`extensions.py` 定义执行所需的能力、调用作用域及租约契约 |
| `application/inputs/` | 输入准备、策略评估、受理回执和队列；`admission.py` 拥有用户输入受理、初始发布和按输入身份查询回执 |
| `application/context/` | `preparation.py` 提供上下文构造与记录，`compaction.py` 组合默认压缩流程，`summary.py` 实现摘要生成 |
| `application/models/`、`observations/` | 模型查询和执行、会话快照与事件订阅 |
| `application/configuration/`、`plugins/`、`provider_auth/`、`transfer/` | 对应能力的应用用例及投影 |
| `application/supervisor.py`、`tool_calls.py` 等独立模块 | 任务调度、工具批次事务和各自的资源协作单元 |

RunLifecycle 拥有持久转换，Supervisor 拥有会话调度、执行队列和执行许可，Runtime 拥有单次运行协作。
Supervisor 的每个任务持有一种类型明确的执行操作；输入、继续、预留 Run、审批、回答和子任务恢复各自携带
所需参数，任务对象只维护共有的调度、完成与取消状态。Core 的运行转换函数拥有续接时的状态准备规则。
RunLifecycle 提交模型请求与 Run 预算，结算已请求的中止并发布对应事件。RunDriverExecution 调用默认或绑定的 Driver，拥有每次决策的能力绑定和租约。在预算允许发出模型请求时绑定一次，响应产生的工具沿用该绑定。程序化工具在当前模型轮次取得独立决策绑定。RunCompletion 在执行边界读取用量，结算终态 Agent 与续接决定，发布完成观察，释放 Run 租约，再推进会话队列。
Runtime 通过装配的窄回调报告会话推进机会，不引用具体调度器或 Host。调度按当前队列事实安排执行，
TUI、AgentService 和任务协调器保留自己的业务身份、授权与结算。
`agents/budgets.py` 从 SessionStore 与用量账本读取共享预算事实；AgentService 拥有派遣、等待与结果交付的事务状态。
账本按有界批次逐 Run 核对派发计数与报告覆盖，只返回预算所需的原始消耗与完整性。
输入、观察和模型请求协作者不取得完整 Runtime 的控制权。`application` 与 `sessions` 包入口不加载服务或后端；
契约和实现从定义模块显式导入，会话契约可在不加载存储及运行服务的情况下使用。

`application/models/catalog.py` 定义模型目录契约、固定模型目录和原生模型投影。
`local_configuration.py` 装配 ConfigurationFacade 的本地配置协作者，持有文件配置解析与
ConfiguredModelCatalog，负责配置路由、adapter 配置缓存键、并发构造及关闭；Runtime 通过目录协议和
配置、提示词、技能查询回调取得当前能力。
AgentDefinitionService 显式接收默认模型路由查询，在调用时取得当前路由；Agent 配置不提供 Provider 配置的装配信息。
模型目录把已解析的 `ProviderRuntimeOptions` 交给 `providers/factory.py` 装配适配器。
三个内置 HTTP Provider 保留各自的公开构造参数，共用 `providers/http_provider.py` 的连接和重试逻辑。
Chat Completions 和 Anthropic Messages 在 `providers/chat_messages.py` 选择流式或单次 JSON 请求。Responses 在自己的适配器中管理续接状态。

`application/configuration/live.py` 负责配置保存、运行时发布和失败补偿。LocalApplication 装配 MCP
协调与 Skill 目录，每个运行实例分别串行处理同类编辑。配置管理器在文件事务内取得写入前后的状态。
TUI 转换表单并呈现结果。离线 CLI 直接使用 ConfigurationFacade 修改配置。
压缩配置的在线保存由 LiveConfigurationService 解析所选模型的运行适配器并校验推理选项，再调用 ConfigurationFacade
保存持久配置。运行目录可以由嵌入宿主注入，其模型能力与磁盘配置各自保留约束；TUI 只转换表单和路由格式。

用户提交由 `UserInputRequest` 表达。`InputAdmissionService` 识别重复提交和目标历史，取得技能、附件与控制器快照，
在持久受理前执行输入策略。Host 绑定会话目录和受理租约中的插件包声明。Skill 系统在工作线程按包身份编目，输入受理从可用条目读取选中的正文。受理提交后，队列与会话持有这些指令。附件与资源引用的文件读取也在事件循环之外执行。策略读取的扩展租约覆盖受理提交。
插件命令和运行时通过 `queued_plugin_batch` 将 `AttributedSessionInputBatch` 转为有序输入。
`QueuedInputQueue` 在会话写锁内替换同一插件贡献中具有相同 `coalesce_key` 的待处理输入，并生成队列事件。命令的替换、入队与 Harness 变更在工作线程中一次提交。
Host 输入重试按身份取得原回执，需要选择 Driver 时在锁外解析，写入前在锁内复核。`InputSessionSettings` 随用户输入受理在同一事务生效。
`QueuedInput.to_message` 将已受理的正文、技能和来源绑定到消息。执行和历史回读共用正文构造规则，各自持有独立的技能内容。运行时负责校验资源、展开附件和插入来源历史，
Run 启动与转向通过同一个领域函数关联输入与消息，并在追加消息时一同提交消费状态。

已有空闲会话通过 `RuntimeService.run` 取得执行权后，可用一次提交受理输入并启动 Run。新会话先原子发布会话与首条输入，持久回执可在 Run 启动前返回。
Supervisor 使用受理提交返回的回执与会话头调度 Run。重复提交从同一次存储读取取得两者。
SessionService 从当前历史代次选择可继续的 Run 或待消费输入。Supervisor 用返回目标分配执行槽，Run 取得会话执行权后再确认身份与历史代次。

宿主由 Supervisor 的共享 FIFO 调度后续工作，裸 Runtime 直接推进。两者都通过 `RuntimeService.run_pending_inputs` 消费队列。
`RunStartExecution` 选择预留 Run 的队首输入，或一组可共同启动新 Run 的输入。`run_prepared` 接收预留 Run 的初始任务。
启动用例取得会话执行权后核对历史代次、活动 Run 和输入身份，将消息、输入消费与 Run 启动一起提交，再交给 `RunDriverExecution`。
`SessionService.input_result` 将已消费的回执定位到原 Run。显式继续核对来源 Run 和历史代次，恢复原检查点或启动获准的后继。
`application/runs/interactions.py` 负责审批、回答和子任务交付。每个入口核对自己的交互身份，
共用锁内读与裁决、原子提交、通知和释放后调度的顺序。

`ToolCallCoordinator` 从同一个模型请求结果构造助手消息和批次，保留推理、Provider continuation 及按源顺序绑定的调用身份。程序化 Driver 批次使用自己的检查点和生产者身份。协调器在每个调用内依次执行权限复核、开始提交、工具调用、问答解析和结果提交。`schedule_tool_calls` 负责顺序或限并发调度，批次由 `RunLifecycle` 按源顺序发布。工具协调通过 `AgentControlExecutor` 发起控制操作或等待子任务。LocalApplication 在启动前装配目录、Supervisor 和 Agent 服务。Driver 在一次执行内使用绑定的共享预算查询，每次实际请求都核对剩余额度。
Run 恢复与终态结算由对应流程在持久边界调用 Agent 服务。

`sessions/snapshots.py` 在内存中准备会话头、消息顺序、Harness 检查点以及输入与工具事实。
`sessions/backends/records.py` 组装原生会话快照，写入快照共用的事实表。创建快照时，Files 在暂存目录完成写入后发布，SQLite 在单个事务内发布。
处理 `SessionCommit` 时，`sessions/backends/commits.py` 加载裁决所需的事实，调用 `core/session_commits.py`，再将裁决写入两种后端共用的表。涉及历史文件的写入由 Files 通过提交日志恢复，SQLite 将消息、请求正文和事实写入同一事务。
读取检查点时，应用通过 `SessionHarnessReader` 在一次一致读中取得会话及其引用的 Harness。Files 与 SQLite 均提供这对记录，跨记录写入通过 `SessionCommit` 原子提交。

Runtime 通过 `RuntimeExtensions` 获取当前能力，通过 `RuntimeCapabilities` 持有一次决策的租约。
RunResources 拥有单次 Run 的工具选择：控制器可见范围、派遣能力上限与 Agent 控制工具在此组合。
控制器查询仍随 Run 所有权动态读取，释放运行资源后不保留控制器授权。
`PluginRuntimeResource` 与 `ExtensionCatalogLease` 分别实现这两个契约，插件层拥有代次资源及安装、激活和候选发布状态。
默认 Driver 通过 RuntimeExtensions 的原生 `driver_scope` 进入扩展调用作用域，插件宿主负责 SDK 转换、
身份、授权和退出失效；插件 Driver 的适配 handler 拥有自己的作用域。Runtime 不引用插件实现或 SDK 类型。
Provider 绑定由本地装配直接注入协议适配器，插件运行资源在请求时提供对应代次的绑定。
`LocalApplication.build` 装配完整执行环境；`from_runtime` 接收调用方已装配的 Runtime 及模型能力。
`build_local_runtime` 提供独立本地 Runtime，插件协议通过显式 Provider binder 接入。每个 Runtime 持有自己的基础注册表。由它装配的 Host 用这组注册表构造扩展目录。插件管理和 Agent 定义入口只装配各自需要的基础能力，Run 使用已绑定决策的目录。
未绑定的协议可保留模型路由与会话管理能力，实际模型请求报告不可用；连接检查由
`open_local_provider_runtime` 持有所需的 Runtime 和协议插件生命周期。
Core 的 `SessionControllerRegistry` 表达控制器契约、调用规则与可用性，插件适配器负责 SDK 转换及代次归属绑定。
`RunDriverRegistration` 归 Core；执行者使用其原生 handler 和持久绑定，不依赖插件注册表实现。

工具首次执行与恢复共用 `tools/executor.py` 的回调执行边界，统一取消收尾、迟到结果保留、异常转换和
结果归类；恢复入口负责恢复前的契约判断。Executor 返回结果、待输入或控制意图，
ToolCallCoordinator 与 RunLifecycle 负责结果事实、控制变更和批次发布的提交顺序。

控制状态快照与续接检查点显式接收调用方取得的 SessionControlState，读取时机与事务边界由调用方控制。
Core 的 `SessionControlState.run_snapshot` 定义控制快照表示，`RunRecord` 提供控制归属和预算的按需读取。
预算的持久表示由领域统一解释，运行配置、子任务约束及查询展示各自选择所需策略。
Host 按请求中的 Session、Run 和交互身份提交一次决定。同批工具仍在执行时，Supervisor 等本地所有者交权。
执行和冷恢复按调用顺序投影主审批身份，并按共同的等待优先级确定 Run 和批次阶段。
审批、问答和子任务等待通过 RunExecutionOwnership 的停驻执行作用域取得锁、重读 Session 和目标 Run，
并在离开作用域时释放执行权；完整工具批次只在锁内读取。Run 选择与恢复使用 RuntimeSessionSnapshot。
交互结果与其下一执行边界由 RunLifecycle 一次提交，包含回答或审批事实、批次等待阶段及对应事件。
Runtime 消费该提交结果继续执行或保持等待，释放锁后再推进会话调度。

会话观察为当前执行提供连续的输出、工具状态和待处理交互。任务清单与统计通过查询取得当前快照，
Host 在页面进入、相关操作完成或显式刷新时读取。MCPManager 在进程内运行记录变化时通知消费者，
Host 查询当前记录并投影连接状态和工具数量；各消费者独立合并通知。仓库负责持久化与查询，不承担界面变化检测。
框架不依赖 Host 的组件、消息泵或绘制周期；页面选择、显示优先级、渲染缓存与刷新时机归各 Host 管理。

## 终端呈现与功能界面

| 位置 | 职责与边界 |
|---|---|
| `tui/view_models.py`、`status.py` | UI 记录和状态投影；欢迎页不依赖 TuiController 实现 |
| `tui/conversation/` | Transcript 投影、历史记录、Markdown/行渲染、完整会话控件 |
| `tui/composer/` | 输入框、命令提示、队列、草稿、附件、技能选择及欢迎输入表面 |
| `tui/interactions/` | 审批、问答、计划确认与表单投影 |
| `tui/menus/` | Choice 记录、选择/编辑/确认菜单及共用行呈现 |
| `tui/menus/sessions.py` | 会话菜单的领域筛选、标题与分组投影，不持有 App 或 Controller |
| `tui/host_screen.py`、`styles.py` | 宿主屏幕的剪贴板和页面生命周期交互；应用布局样式 |
| `tui/features/` | providers、plugins、configuration、tasks、prompts、transfer 的屏幕与工作流 |
| `tui/widgets/` | 跨界面共用的品牌、活动和状态小控件 |

`app.py` 拥有界面任务和视图协调，`controller.py` 衔接应用服务。完整 Widget 类持有自己的
渲染任务、滚动锚点和交互状态。providers、plugins、tasks、prompts 与配置菜单各自是独立工作流对象。
`menus/workflows.py` 集中表达它们共用的菜单操作：当前 Controller 和主题查询、页面展示、通知及
任务启动。App 绑定这些操作并拥有 Textual 事件、导航 worker 和关闭顺序；工作流不持有 App。
跨功能导航通过显式回调完成。Controller 与主题按使用时查询，启动恢复及主题切换无需重建工作流。
`features/transfer/workflows.py` 的 DataTransferWorkflow 独立持有进度和屏幕弱引用，通过窄操作契约与
导航、通知、任务启动回调协作。App 拥有传输 worker，关闭菜单不会取消已接受的文件操作；
菜单自己的检查与选择读取仍由 Screen 管理。操作入口取得当前 Controller，以支持启动恢复后的依赖替换。
`composer/draft_persistence.py` 独立拥有草稿保存任务、修订号、防抖等待与提交前刷盘，
App 保留草稿内容、偏好、错误通知及关闭顺序。保存器在写入时取得当前快照，不依赖 App、
Controller 或 Textual；提交取消时保护已有保存任务，关闭时等待其完成。

`theme.py`、`welcome/`、终端平台适配和渲染基础各自承担独立职责。欢迎输入表面的 `WelcomePanel`
属于 `composer/surface.py`，可选主题包通过欢迎页接口提供页面。

## 插件宿主

| 位置 | 职责与边界 |
|---|---|
| `plugins/inprocess/` | 私有模块加载、SDK 上下文、工具和策略适配、贡献转换 |
| `plugins/worker/` | 双向 RPC 客户端、实例生命周期、wire codec 及具体能力适配 |
| `plugins/contributions/` | 声明记录、准备、绑定、投影、契约与显式贡献类型清单 |
| `plugins/catalog/` | generation gate、绑定包装、Catalog 构建、快照和租约 |
| `plugins/lifecycle/` | 激活、代次、候选就绪与资源释放 |
| `plugins/installation/` | 包校验、安装、发布、来源、支架及声明路径解析 |
| `plugins/configuration/` | 配置 schema、凭据绑定校验与配置值转换 |
| `plugins/models.py`、`application/plugins/configuration.py` | 安装记录持有配置修订，配置用例负责预览、应用和报告冲突 |

`inprocess/callback_inputs.py` 按 SDK 参数类型选取回调字段，`plugins/harness_calls.py` 在调用时绑定会话状态视图。
`worker/adapters.py` 注册会话回调时绑定 RPC 方法及其请求编码和结果解码函数。`worker/codec.py` 只编码 worker 协议公开的字段。路径校验与错误定义位于
`installation/paths.py`，包校验和 MCP 声明处理共用它。`contributions/inventory.py` 保留显式、
封闭的贡献类型清单与注册顺序。每项登记该类型使用的准备、投影、协议或资源适配器。系统提示和上下文观察按种类保存已准备的提供方，由同一登记选择目标注册表和提取发布身份。动态工具组保留独立的修订和调用 gate，后台服务保留启停与 owner 交接。Skill 由资源加载器准备，目录发布时按 `SKILL.md` 位置合并，同名包可各占一项。

`prepare_contributions` 编排准备过程，宿主注册表由 PluginRuntimeResource 持有。
`preparation_rules.py` 依据 Manifest、owner 和贡献值完成校验与绑定。静态贡献与动态工具组复用这些规则。
每类准备函数返回本类条目。宿主按发布目录使用的贡献标识查找缺失的可选项，MCP 资源加载器提供连接诊断。
Worker 按 Manifest 顺序适配握手中报告的可用条目。Worker 适配器仅在类型检查时引用实例类型，宿主按需加载清单。
循环依赖检查覆盖函数内导入。清单完整性由类型覆盖测试验证。后台服务的作用域、代次交接及回收由生命周期用例验证。插件输入、执行契约及资源在各自的运行边界校验。
SDK 与内置插件具有独立边界；装配和加载边界提供插件发布身份，插件层统一准备工具身份、执行契约与依赖指纹，
调用与恢复逻辑不按插件来源区分规则。
Catalog 将续接策略的发布记录投影为领域控制器引用，Session controller registry 判断当前激活契约是否可用；
Runtime 消费这些结果并拥有检查点更新及租约寿命。
通用工具执行器只比较这些身份与契约，不解释插件包、供应类别或发布流程。插件状态在提交入口验证，
底层写入负责原子发布。进程内适配器将私有模块、数据句柄和工厂返回的实例交给所属代次，校验并转换 SDK `ContributionSet`。worker 实例负责握手、编解码和贡献转换。两条路径向生命周期组件提供同一种宿主贡献记录，准备失败时由代次收尾。
命令的说明、用法、参数选项和会话要求由准备规则读取 Manifest。SDK 与 worker 提供处理函数和超时。两种加载方式都将服务与工具组随贡献交给所属代次。
插件配置用例通过 `ConfigurationStore` 读取目标并条件保存。未启用目标的写入和审计由一次后台操作完成。活动目标由生命周期组件持有发布任务，工作线程执行条件提交，事件循环切换目录、开关 gate 并交接服务。
禁用插件时，生命周期组件先在存储锁内核对并提交激活状态，再撤销相关代次的调用资格、切换有效目录。旧代次按其在途任务与租约收尾。

## 协议与基础设施

| 位置 | 组织依据 |
|---|---|
| `providers/openai_responses/`、`openai_chat_completions/`、`anthropic_messages/` | 按线协议组织 adapter、codec 和协议专属流处理；认证仍归 auth，共享传输、重试和工厂保留独立模块 |
| `sessions/backends/files/`、`sqlite/` | 后端专属 store、commit 和索引；portable、共享查询、layout 与锁保持后端中立 |
| `tools/builtin/` | 内置工具与显式注册；Agent 控制工具按能力绑定 |
| `tools/builtin/search/` | `registration.py` 选择并装配搜索后端；`glob.py`、`grep.py`、`ripgrep.py` 各自拥有工具参数、执行和结果呈现；`files.py` 提供共享路径、遍历与忽略规则 |
| `config/providers/` | Provider 配置管理、codec、运行解析与模板存储；共享声明位于 `config/provider_models.py`，内置模板位于 `config/provider_templates/` |
| `cli/parsers/` | 命令族的完整参数注册函数；`cli/parser.py` 保持明确的注册顺序 |

Core、Auth、MCP、Automation、Billing、Resources、Skills 和 Transfer 各自组织领域规则与实现。
`core/session_ports.py` 定义会话事实、执行锁和目录读取契约，`session_queries.py` 与 `session_facts.py`
定义后端中立查询表示；`sessions/index.py` 拥有索引文档版本与物理表示。归档发布契约
SessionTransferStore 位于 `sessions/portable.py`，由本地传输装配使用，运行用例只依赖会话端口。
两个会话后端复用 `sessions/sqlite_facts.py` 的有界事实读取与提交准备，后端各自拥有事务和物理布局。
资源元信息是不可变值，在构造与替换时校验；文件读取边界负责当前文件归属、可用性和大小。
不建立统一 infrastructure、foundation 或 utils 容器；新分组应对应多个实际协作者或完整、可独立理解的定义集合。
搜索后端单向依赖共享文件搜索规则，不互相引用或反向依赖注册模块；后端在工具装配时确定。
AskUser 的数据契约位于 `tools/builtin/ask_user_contract.py`，工具实现与 Host 表单共用它。
通用 Run / ToolInputRequest 管线保留不透明 JSON，不依赖具体问答字段或业务插件；Host 负责解析呈现契约。

## 导入、测试与演进

内部代码从定义模块导入；`application` 和 `sessions` 的包入口仅标识命名空间，
`providers`、`tools` 等包保留明确的能力导出。目录不承担路径代理或隐式注册职责。
递归架构测试保护顶层依赖及契约、协议和 Host 边界。源码定位、类的 `__module__` 与诊断 logger 名称
属于 Python 模块元数据，不作为业务数据格式或插件协议。
显式运行时模块依赖（含函数内导入）由循环依赖测试约束；`TYPE_CHECKING` 中的纯类型引用不构成运行时边。

TUI 应用集成场景位于 `tests/tui/app/`，共用构造函数和受控 Provider 分别位于 `support.py`、`providers.py`。
通用异步等待使用 `tests/tui/helpers.py`。组件测试与跨 Host、恢复、资源和并发测试具有不同的验证边界；
monkeypatch 应指向被测代码实际查找依赖的位置，而非机械地指向依赖定义模块。

新增 Host 复用应用用例与契约；新增协议、存储后端或业务插件在各自边界接入并满足既有契约。
只有第二个真实消费者或明确的状态所有权变化，才构成提取新端口或协作对象的理由。
RuntimeService、AgentService、OuroTuiApp 及存储类各自持有事务或资源协作状态；模块大小必须服从这些所有权边界。

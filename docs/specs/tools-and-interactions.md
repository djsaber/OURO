# 工具与人机协同规格

## 目标与范围

工具系统把模型请求转换为受 schema、权限、取消和持久化约束的执行。模型错误调用应形成可回灌结果，
基础设施错误应明确终止或诊断，不能产生不可解释的半状态。

## 工具契约

Host 在注册和替换时接收工具定义的独立副本，包含嵌套的参数 Schema、结果 Schema 和 metadata。公开查询和注入的上下文构建器取得独立值。目录发布共享已接收的定义和处理器，在途请求沿用已选版本。

`ToolDefinition` 描述：name、description、参数 schema、结果 schema、权限模式、来源和 metadata。
工具来源为宿主工具（`builtin`）、内置插件工具（`builtin_plugin`）、用户插件工具（`user_plugin`）或 MCP 工具（`mcp`）。插件贡献的 MCP 服务所发现的工具同样标记为 `mcp`。
`canonical_id` 表达稳定工具身份；Host 工具未指定时使用 `ouro.host/tools/<name>`，插件工具由贡献准备边界赋值。
审批与恢复使用已保存的工具身份、权限、执行变体及所属插件的执行契约。当前参数 schema 检查本次调用的实际参数。新增可选参数或更新返回结构后，已有的有效调用可以继续。
`result_schema` 声明可供 Driver 和插件消费的结构化结果。框架在注册时校验 schema，在执行后校验结果归属和统一的 ToolResult 结构。
同一工具能力的不同执行语义通过可选 `execution_variant` 声明；它参与执行契约，不改变规范身份或授权范围。
`ToolCallRequest` 保存 Provider 调用身份、参数和原始顺序。`ToolInvocation` 增加 Session/Run 上下文。
持久执行绑定只投影已知身份与授权字段，不因额外审计字段拒绝读取；调用参数必须由 Call 或显式参数覆盖持有，不能混入绑定。
`ToolResult` 保存模型内容、结构化业务结果、错误标志和资源引用。`content` 接受字符串或有序的
`TextContent` / `ImageContent` / `AudioContent` / `VideoContent` 列表；字符串是单个文本块的简写。`content_blocks` 给出统一内容序列，
`text_content` 只提取文本供日志和 Observer 使用。模型消息与执行结果复用 `core.content` 类型，
不通过 `structured`、metadata 或 Markdown 文本隐式传输媒体。

结果与呈现的边界见[工具结果架构](../architecture/tool-results.md)。结果提交保留内容块；Provider 请求通过
`ToolResultProjector` 投影为原生工具内容与零到多个补充上下文片段。补充片段统一位于整批结果之后，带调用
来源标记，不写成 canonical 用户输入；该能力不依赖特定工具名称或图片类型。

注册时验证 schema；执行前使用同一 schema 验证参数。未知工具或非法参数返回 error `ToolResult`，
不进入审批或实际 handler。

预检、实际执行和恢复共用准入顺序。Host 刷新当前 Session controls，检查工具契约和实际参数，
再向已注册的 ToolPolicy 提供独立的参数视图，最后合并宿主权限、策略决定与已取得的审批。
参数在每个边界验证一次。工具策略覆盖作出本轮决策时及本次准入时活动的 controller，只能收紧权限。等待期间的权限变化或用户修改的参数在下次准入时生效。

内部 Tool 的执行回调固定为 `handler(invocation, context)`，恢复回调固定为
`resume_handler(invocation, resolution, request, context)`，各参数按位置传入。取消信号通过 `context.signal`
访问。构造 Tool 时验证签名能接受对应参数；执行和恢复直接调用，不探测参数名，也不在失败后换一种签名重试。
回调可以同步或异步，由 `invoke_owned_callback` 隔离同步工作并拥有取消收尾。取消先关闭插件的调用视图，
再等待所属线程或异步任务结束；返回的观察与已撤销的业务提交资格分开处理，不遗弃线程或重放副作用。

公开 SDK 的 Tool / resume 回调可只接收调用对象，也可接收执行上下文。贡献适配在装配时确定调用方式并保留
同步、异步属性；非法签名在装配时失败。SDK、MCP 和 generation gate 的输出均遵循上述内部 Tool 签名。

## 内置工具参数

Read、ViewImage、Write、Edit、Glob、Grep、TodoList 和命令行工具各自以参数模型定义字段、默认值、约束和描述。
公开 JSON Schema 从模型生成，处理器在入口解析为类型化参数，再执行文件、进程或 Session 操作。

- JSON 整数接受 `1`、`1.0` 等无小数部分的数值，并解析为 Python `int`；不接受布尔值、数字字符串或有损转换。
- 布尔字段只接受布尔值；这些工具及 TodoList 条目拒绝未知字段。参数错误必须在副作用前返回。
- 省略字段使用模型默认值；只有声明可空的字段接受 `null`。搜索路径和命令工作目录可空，表示使用默认目录；
  Grep 的可空过滤条件表示不设该过滤。原生后端的 `-C` 可空表示无上下文；Python 后端表示分别采用 `-A`、`-B`。
- TodoList 必须传入完整的 `todos` 列表，`[]` 表示空列表，`null` 非法；命令超时必须是有限正数，省略时为 30 秒。

AskUser 复用其交互参数模型；Agent 控制工具从 Run 目录投影参数契约。动态插件和 MCP 工具继续在适配边界
发布和验证各自 schema。参数类型约束不替代权限、路径归属、文件状态和持久化提交等执行时条件；审批修改参数后
仍须重新验证，不跨等待阶段复用校验结果。

## 内置工具

- Read：只读取 UTF-8 文本文件，不承担目录枚举；使用 1 基 `offset` 和 `limit` 分页，按
  `<行号>\t<内容>` 返回，单次至多 1000 行或 100,000 UTF-8 字节；
- ViewImage：读取本地图片，返回类型化图片内容与路径、尺寸说明；`detail` 可选择默认缩放或原始分辨率；
- Write：以覆盖或追加模式写入 UTF-8 文本，并自动创建缺失的父目录；
- Edit：执行精确字面文本替换，默认替换首处，可显式选择替换全部；
- Glob：按文件名、扩展名或目录模式发现文件；优先使用 ripgrep 枚举文件，不可用时使用 Python 遍历，
  两个后端共享匹配、计数与结果选择契约；
- Grep：启动时优先选择 ripgrep，不可用时使用 Python 实现，按所选后端发布搜索参数与描述；
- TodoList：校验并展示本次传入的完整任务列表，返回文本和结构化条目；
- 命令行工具：启动时检测宿主可执行 shell，仅暴露一个与实际执行方言同名的工具；Windows 依次选择
  PowerShell 7、Windows PowerShell、Command Prompt，POSIX 系统依次选择 Bash、POSIX sh；
- AskUser 返回普通 `ToolInputRequest`，由 Host 保存并展示该调用的问题。
- SpawnAgent、SendAgentMessage、InterruptAgent：从 parent 当前决策绑定目录投影的
  product-owned Agent 控制工具；只在标准 Agent-capable composition 中出现。

Glob 和 Grep 通过 `ToolExecutionContext` 解析搜索路径，由搜索后端执行忽略规则。TodoList 是无状态工具，不读取或写入
Harness；每次调用独立处理输入，可与其他兼容工具同批顺序或并行执行。任务列表通过普通工具调用与结果保留在
会话历史中，模型每次提交完整列表。三者由基础 `ToolRegistry` 在组合根注册，不依赖插件 generation 或启停生命周期。

Glob 和 Grep 的 Python 后端使用跨平台 `os.scandir` 遍历，复用目录项的类型和属性信息，关闭目录句柄后再产出文件。
遍历保持当前目录文件优先、子目录按名称深度优先的确定顺序，跳过符号链接、版本控制元数据和敏感文件。
Python 遍历按目录缓存忽略规则链，缓存不跨调用。忽略文件按 `.rgignore`、`.ignore`、`.gitignore` 的顺序确定优先级；
同类忽略文件中，较深目录的规则优先，与 ripgrep 一致。
每个目录预先绑定忽略规则的相对路径前缀，文件过滤在构造完整路径与读取文件属性之前执行。

Grep 的 `exclude_dirs` 接受目录名称或相对于搜索根目录的路径列表。单个名称如 `node_modules` 匹配任意深度的同名目录；
多段路径如 `vendor/generated` 只匹配根目录下的指定子树。匹配区分大小写，按字面值处理，支持 `/` 与 `\` 分隔符；
不接受绝对路径或 `..`。排除在目录遍历时剪枝，优先于 `include_ignored` 和文件包含过滤；显式文件路径不受该参数影响。

Glob 遍历全部候选以保留准确命中总数，使用有界堆选取最新的 K 个结果；相同修改时间按相对路径排序。
对 M 个命中，结果选择的时间复杂度为 O(M log K)，结果候选空间为 O(K)，无需保存和排序全部命中。
原生后端通过 PATH 检测并绑定 `rg`，调用 `rg --files --null`，以流式回调消费完整路径列表；进程输出捕获上限
不影响准确总数或结果选择。NUL 分隔保留含换行符的文件名，路径按文件系统编码解码，结果统一使用 `/` 分隔符。
用户 glob 由两个后端共享的匹配器处理，不传给 `rg --glob`，避免包含式 glob 覆盖忽略规则或改变路径锚定语义。
仅对匹配文件读取修改时间；空文件、二进制文件及大文件均可被发现，不读取文件正文。原生枚举复用进程取消和回收边界，
超时为 30 秒；失败或超时返回错误，不把部分枚举结果当作完整统计，也不切换后端重试。
Python Grep 对区分大小写且不含正则元字符的模式使用字符串查找，未命中的文件无需拆分为行；其他模式使用 Python
正则匹配。文件列表模式找到首个匹配即停止该文件的匹配计算；不含行分隔符的字面量模式可直接判定文件命中，
无需拆分或统计每个匹配行。内容与计数模式保留准确匹配行总数，计数模式不构造匹配内容和上下文。
多行匹配按匹配跨度顺序产出行号并去重，无需构造完整行号集合再排序。文件读取前检查大小，
读取过程中继续执行大小上限，避免完整读取已超限文件。Python 后端保留按修改时间排列的文件列表、匹配行计数和分页输出。

原生 Grep 通过 PATH 检测 `rg`，检测结果绑定参数模型、描述与可执行文件。原生后端直接以 argv 调用 `ToolExecutionContext.run_process`，不经过 shell，
复用取消、进程树回收、超时和有界输出。退出码 1 表示无匹配，其他非零退出码或超时表示错误；错误不触发后端切换。
禁用 ripgrep 配置文件，避免用户环境隐式改变工具行为。

原生参数包括 `pattern`、`path`、`glob`、`output_mode`、`-C`、`-i`、`fixed_strings`、`include_ignored`、
`exclude_dirs`、`timeout_seconds`。输出模式为文件列表、带行号及上下文的内容、逐文件计数；保留原生命令的路径格式和顺序，
不提供排序或分页，截断时需缩小搜索范围。每次搜索启动一个进程，默认超时 30 秒。

ripgrep 负责原生遍历，支持自身的 Unicode 正则、glob、`type` 和 `multiline`；正则不支持反向引用或环视。
包含式 glob 按原生规则覆盖忽略规则和类型过滤，多行模式的计数表示正则匹配次数。
目录排除按字面值转义为 ripgrep 的排除 glob，并置于包含过滤之后。原生后端包含隐藏文件，排除 `.env`、`.env.*`、
版本控制目录、遍历中遇到的符号链接和超过 32 MiB 的文件，采用原生二进制检测。显式文件绕过忽略与文件过滤，
但仍检查敏感文件和大小。

写入、编辑和命令行工具默认可由权限配置要求审批。Read/ViewImage/Write/Edit 的路径和命令行工具的工作目录统一经过
`ToolExecutionContext` 解析；相对路径以 Session workspace 为基准，未配置时使用宿主当前目录，绝对路径和符号链接
按宿主文件系统解析。工作空间内外的路径遵循相同调用授权。Read 在文件 IO 边界流式执行自身的行数和 UTF-8 字节上限，
返回 `next_offset`、实际行数与截断信息，避免为截取一页而全量载入文件；工具结果在 executor 边界对全部文本块
共享 `max_output_chars` 上限并标记截断，媒体 URI 共享独立的 `max_output_media_chars` 上限（默认 20 Mi 字符）。
媒体超限整块替换为说明，保留的媒体不切片、不解码。请求级内容预算独立于执行结果限额。

命令行工具的模型可见 name、方言描述和执行包装必须由同一个检测结果生成，不能用 `Bash` 名称委托宿主
默认 shell。Shell 方言通过执行变体区分，包括 PowerShell 7 与 Windows PowerShell；可执行文件路径属于本机绑定。
PowerShell 以无 Profile、非交互、UTF-8 文本模式运行；Bash 以无 Profile、非交互并启用
`pipefail` 的模式运行。各方言描述需明确其引用、管道、路径、可选程序探测、错误状态与非持久会话等常见
陷阱。若没有支持的 shell，则不注册命令行工具，不能暴露一个实际无法执行或会落到其他方言的定义。

## 查看图片

`ViewImage` 的描述为 “View a local image file from the filesystem when visual inspection is needed.
Use this for images already available on disk.”。JSON Schema 由严格参数模型生成，只接受：

- `path`：必填、非空的本地文件路径，绝对路径或相对于 Session workspace 的路径；
- `detail`：可选的 `high | original`，默认 `high`，不接受 `null`。

`high` 保持宽高比，将超过 2048 像素边长的图片缩小到 2048 × 2048 范围内，不放大小图；`original`
不缩放。两者都应用 EXIF 方向。PNG、JPEG、WebP 在无需转换时复用经过解码验证的原始字节；GIF、BMP、TIFF
以及需要缩放、方向校正的图片转换为静态 PNG。动画和多页图片只返回首帧，并在结果文字中明确说明。
格式由内容识别，不依赖扩展名；SVG、PDF、损坏文件和非普通文件返回工具错误。

工具声明 `read_only`，默认自动执行，遵循统一权限覆盖、会话审批模式与 ToolPolicy。
文件读取与 [Pillow 解码](https://pillow.readthedocs.io/en/stable/reference/Image.html) 在宿主拥有的同步 worker
中执行，并在阶段边界检查取消。Pillow 在文件读取与取消检查通过后按需导入，同一进程复用 Python 模块缓存；
启动和工具注册不加载图片库。源文件至多 32 MiB，选定帧至多 40,000,000 像素；媒体结果遵循执行上下文的
编码字符限额，PNG 编码在写入缓冲区时实施上限。读取不修改源文件，不生成缩略图文件，不缓存文件内容；
读取期间发生的文件大小或修改时间变化会使调用失败，模型可以重试。

结果使用标准 `ToolResult.content` 保存文本与 `ImageContent`，`structured` 只保存路径、尺寸、格式、detail、
缩放/首帧标志和字节数。工具不选择供应商协议，不注入消息；原生工具图片、补充用户上下文与不支持图片输入时的
文本反馈由[通用结果呈现](../architecture/tool-results.md)处理。TUI 展示路径与输出尺寸，不渲染 Base64。

## 权限

工具权限裁定调用能否通过 OURO 执行，不创建文件系统或网络隔离。用户接受动作及受信扩展的执行能力，
系统校验并执行授权决定；资源访问仍受宿主系统和外部服务约束。`effect` 是工具的行为声明，用于调度、工具筛选与策略，
不是系统调用级的只读保证。

权限模式包括：

- `auto`：schema 通过后可执行；
- `approval` 模式下生成该 Call 的 `ApprovalRecord`，批准后重新按实际参数准入。
- `deny`：硬拒绝调用，不允许会话级 `auto` 或一次审批绕过。

配置按工具名覆盖 definition 默认值。审批可批准、拒绝或替换参数；替换后的参数必须重新验证。
拒绝生成 error ToolResult 并继续模型循环，不把用户拒绝当作应用崩溃。

## 工具批次

一次完整 Provider 响应中的所有 tool calls 组成一个原生批次。插件 Driver 也可以主动提交批次，
保存 Driver 来源和 checkpoint。两种入口共用准入、执行、等待和发布流程。`ToolCallBatchRecord` 是按需显式物化的工作集，包含：

- batch/turn/assistant message identity；
- execution mode 和 max concurrency；
- 每个调用的 request、invocation、approval、result 和 result message；
- 接受、等待交互、执行、完成或恢复阶段。

Run 仅保存批次引用小头；原请求、实际执行参数、确定结果与等待状态分别按
[工具事实存储契约](session-persistence.md#工具事实存储)持久化，不序列化完整工作集。

`batch_behavior` 声明批次组合约束，与执行顺序独立：

- `compatible` 允许与其他调用组成批次，按批次头保存的宿主设置调度。
- `exclusive`：所在批次必须只有这一个调用。无论顺序还是并行执行，混合批次都在任何 handler 执行前整批拒绝，
  每个调用收到 `ExclusiveToolBatchViolation`，包含未执行的事实和涉及的 exclusive 工具名。

EnterPlanMode、ExitPlanMode、CreateGoal、UpdateGoal 和显式声明 exclusive 的插件工具使用该约束。
同批状态切换需要独立提交时，整批拒绝能阻止兄弟写操作抢在切换之前生效。该规则只约束当前批次。
Host 在构建模型上下文时，将 exclusive 约束统一追加到工具描述的请求副本；注册定义与执行契约保持原样。
说明随工具定义发送，运行时仍按结构化契约独立校验。请求呈现、预算与快照见[上下文规格](context-and-compaction.md)。

模型批次原 Call 与 assistant 引用消息在同一个决定中接受，实际进入工具前固定并提交 started。
正常 handler 或 resume handler 返回后，确定观察与待处理提案先通过原生提交保存，再进入 Session control 回调；
回调不占用存储事务或 mutation 锁。每项结果独立保存，不等待其他调用的业务处理，历史按原始 `source_index`
顺序发布并回灌模型。完成批次先统一验证全部资源引用，
再原子发布整帧消息、Call 发布状态、Harness 效果及 Driver checkpoint。
提交成功后才投递 tool-finished Observer。恢复使用固定 Call/Outcome 引用完成整个未发布帧，已发布帧按 Call 状态
中的消息身份读取；完整身份包含 Run 与 batch，Provider call ID 可以跨批次复用。

## 顺序与并行

TUI 设置的宿主 `tool_execution.mode` 和 `tool_execution.max_concurrency` 在接受新批次时保存到批次头。
内置、插件和 MCP 工具遵守同一设置。升级、重启或更改配置后，已接受的批次继续使用原决定。

- `sequential` 按源序扫描就绪调用，一次执行一个 handler。`parallel` 最多占用批次头指定的名额，空出的名额交给后续就绪项。
  调用需要其他结果时，Driver 应在收到完整反馈后另开一批。共享外部资源的安全访问由执行工具及资源方保证。
- 批次预检逐项处理审批。启动和恢复按当时的权限、控制、工具绑定和实际参数准入，显式取消阻止后续启动。
  用户查看一项审批时，另一个已经获准的写操作可能已经发生。拒绝只为目标 Call 生成反馈。
- 问题、审批、子任务等待和确定结果按 Call 保存。等待项交回执行名额，已获准的兄弟项可继续。
  直到就绪项与在途 handler 都交回控制，Run 才公布整次停驻并释放执行权。交互可先显示，答复在取得原 Run 所有权后生效。
  升级前已经停驻的批次在首次正常唤醒后，也可能更早启动已就绪的兄弟项。
- 子工具的 `SpawnAgent(execution_mode=sync|async)` 决定子结果的交付方式。同步等待可与其他交互共存，每个回执匹配自己的委派、Call 和 attempt。
- 每项都有可发布反馈后，模型批次按原 `source_index` 一次发布完整结果帧。程序化调用的结果保留 Driver 来源，
  历史中没有伪造的 assistant 调用消息，原 Driver 通过 checkpoint 接收结果。

## AskUser

AskUser 与普通插件通过同一问题契约接入，可与 Read 同批。每个问题有自己的 Run、batch、Call 身份和
`input_revision`。用户可按任意顺序回答同批问题。追问产生新的版本，提交旧版本的答案会被拒绝。
普通回答可直接生成原调用的结果，可恢复工具则使用已绑定的 resume handler。保存问题时验证 handler 所用的 Harness 版本，
并在同次提交中应用问题携带的状态提案。只读取状态的工具也可能根据旧模式提问，因此这种问题同样受版本校验保护。

## Agent 控制与 child HITL

Agent 控制工具的普通 handler 只返回类型化 `AgentControlRequest`，executor 返回无 ToolResult 的
`control_requested` outcome；`ToolCallCoordinator` 再把请求交给 application `AgentService`。
意图本身不构成观察，不能持久化为空 Outcome。实际控制结果返回后才进入结果保存边界；等待 child 仍使用独立等待状态。
tools/core 不导入 AgentService、RuntimeService 或 Supervisor。SpawnAgent 的
`agent_id` schema、execution mode 与实际解析都来自同一 decision-bound `AgentCatalogSnapshot`；目录没有可派遣
definition 时省略 SpawnAgent，而不是生成非法空枚举。控制名称属于产品保留集，plugin/MCP 不能覆盖。

child 工具权限先与 parent 可下放的工具集合及平台工具筛选规则求交，再应用现有
auto/approval/deny 与 ToolPolicy。`tool_selection=all` 不绕过 hard deny。child Approval 与 AskUser 仍保存在
child Run；根 Host 通过包含 delegation/session/run/tool-call/request identity 的 interaction inbox 精确路由，
错投到 sibling 或 parent 明确拒绝。unattended child 对残余审批和输入请求沿用统一确定性策略，不无限等待。

## 取消与进程

handler 进入前已取消时，executor 返回 `aborted`；进入后仅收到取消或协作式中断，不能证明外部作用未发生，
返回 `unknown_outcome`。Python 任务取消在所属工作收尾后向调用方传播；Run 的 `aborted` 终态不等于工具未执行。

应用管线对同步线程、抑制取消的异步 handler、SDK worker 及恢复回调的确定迟到结果，校验原 Call、started
attempt 和实际执行绑定后独立保存 Outcome。只保存内容、structured、资源和时间等观察，不接受 Harness、
Session control 或 Agent control 意图，不把原 Run 恢复为活动状态，也不向撤销后的历史发布结果。
已发布的未知反馈继续引用其当时字面值。worker 退出而没有返回结果时，仍保持未知，不补造确定失败结果。
独立使用 ToolExecutor 的嵌入宿主需提供结果接收端口，executor 自身不拥有会话持久化。

`ToolExecutionContext` 提供 abort 检查、执行操作的取消结算、可取消 sleep 和 shell 运行。普通工具与 application
Agent control 使用同一取消所有权：操作实际返回完成值时只保留观察；返回等待请求不产生空 Outcome。Shell：

- 在独立进程组中启动；
- 从进程启动起并发排空 stdout/stderr，不使用会先累计完整输出的 `communicate()`；
- 两个 pipe 共用 `max_output_chars` 对应的保留预算，超出后继续排空但不再累计，并分别设置
  `stdout_truncated` / `stderr_truncated`；最终 ToolResult 仍由 executor 执行统一总长度上限；
- timeout 或 abort 时终止完整进程树；
- 有界等待 stdout/stderr 管道 EOF；后代继承 pipe 不能让调用无限挂起；
- 结果标记 timed_out 或 aborted。

管道在字节边界实施硬上限，解码使用 UTF-8 replacement 语义；因此非法字节不会使状态丢失。PowerShell 的
小型完整 CLIXML 仍在 Shell adapter 解码，截断的大型 payload 明确保留 truncated 标志而不伪装成完整 XML。

插件工具应使用 execution context 的协作式 API，不能屏蔽取消信号。

命令行工具与插件 Host 进程服务使用 workspace 作为默认工作目录，也接受其他有效目录。命令及子进程使用
宿主环境授予的资源权限；进程树管理负责取消与清理，不提供资源隔离。

## 恢复

冷启动按 Call 事实恢复。生效的问题、审批、子任务绑定和已确定的结果均保留，包括旧版提前保存为
`waiting_user`、批次仍在执行的 Run。失去所有者且已有 Start 的调用若无结果或可恢复绑定，记为
`unknown_outcome`，其外部操作不会重发。原问题仍能回答。末项结果已落盘时从原引用补齐整帧，
帧已提交时使用原消息和 Driver checkpoint。已消费的 checkpoint 不再交付。

中断执行留下的确定 Outcome 使用其原始观察完成未发布消息。若该执行尚有未发布的 Harness 或 Session control 提案，丢弃提案并追加
`ToolBusinessEffectsNotApplied` 反馈。恢复不再次进入控制回调，也不把丢弃状态意图解释成外部操作未发生。

## Observer 与事件

工具请求和结果成为 canonical 事实后，分别非阻塞投递 `tool_call_requested` / `tool_call_finished` Observer，并产生
batch/call/approval/AskUser 事件。
Observer 失败隔离为 `plugin_observer_failed`，不改变工具的实际结果。

调用接受、started、批次执行阶段、审批等待与决议、用户回答、子结果等待与决议由对应 Call/Run 事实保存。
工具帧的消息、Call 发布状态和 Driver checkpoint 在同一次原生提交中生效。Host 在对应 Call 的审批事实持久化后公布请求，其他获准调用此时仍可执行。
提交成功后直接发送在线通知，使用执行者已持有的 arguments/result_data，不为通知补读磁盘或写入永久事件。
遗漏通知时按事实修订号和消息位置补齐当前状态与成果，不重放过去的审批请求或启动动作。
结果的独立保存仍先于业务结算，历史消息使用固定 Call/Outcome 引用，迟到结果不能改写已经发布的未知反馈。

## 状态效果与历史代次

工具通过调用范围内的 owner 视图提出状态替换/删除。Host 验证输出和控制转换后，将状态效果与对应结果
消息置于同一 `SessionCommit`；结果消息锚点指向该效果之前的版本。同一次结果提交中，对同一 owner 的多份状态提案明确拒绝。
Session control 的返回或错误作为独立框架反馈保存，历史物化时追加到原始观察；控制失败不得覆盖原始 content、
structured、资源或执行时间。组合后的反馈可以是错误，但原 Outcome 仍保留工具实际返回的成功或失败。
需要独立批次提交状态的工具声明 `batch_behavior="exclusive"`。同一次结果提交中的 controls 提案也须相容。
串行执行本身不会刷新同一执行阶段的 Harness 快照。外部写入可能先于提案校验发生。

超时、取消或调用结束会关闭状态视图。撤销后的旧结果仍可保留执行审计，但不得改变当前 Harness、追加
当前消息或恢复旧 interaction。新执行重新检查许可；文件写入等已发生外部效果不参与会话撤销。

## 验收证据

- `tests/tools/test_tools.py`
- `tests/tools/test_executor_permissions.py`
- `tests/application/test_tool_call_batches.py`
- `tests/application/test_tool_observation_order.py`
- `tests/application/test_parallel_tool_observations.py`
- `tests/application/test_tool_process_boundaries.py`
- `tests/application/test_driver_agents.py`
- `tests/application/test_run_drivers.py`
- `tests/mcp/test_sdk_integration.py`
- `tests/application/test_runtime.py`
- `tests/application/test_agents.py`
- `tests/tools/test_builtin_agents.py`
- `tests/tools/test_builtin_shell.py`
- `tests/cli/test_approval_commands.py`
- `tests/cli/test_tool_execution_config_commands.py`

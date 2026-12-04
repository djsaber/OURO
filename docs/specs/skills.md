# Skills 与扩展规格

## Agent Skills

每个 Skill 是包含 `SKILL.md` 的目录。Frontmatter 当前支持：

- `name`、`description`；
- `license`、`compatibility`、`metadata`；
- `allowed-tools`；
- `user-invocable`、`disable-model-invocation`、`argument-hint`；
- 未识别社区字段保存在 `extensions`。

`name` 和 `description` 必填。名称用于展示，可以重复，也可以与包目录名不同。YAML、字段类型和 `allowed-tools` 格式不合法时产生 diagnostic；parser 不修复
无效 YAML、不从目录名补 name、不把列表转换为字符串。

## Skills 发现

用户级 root：

- `OURO_HOME/skills`；
- 系统用户主目录下 `.agents`、`.claude`、`.copilot`、`.codex` 的 skills 目录。

`OURO_HOME` 按显式 `home`（CLI 的 `--home`）、环境变量 `OURO_HOME`、`<user-home>/.ouro` 的顺序解析。
该选择只决定 OURO 原生用户技能目录，不改变其他 Host 的用户技能目录。发现 API 的显式 `user_home`
可单独指定其他 Host 的用户主目录；默认使用系统用户主目录，与 OURO home 独立。

工作区 root：

- `.ouro/skills`；
- `.agents`、`.claude`、`.github`、`.codex` 的 skills 目录。

固定用户目录具有用户作用域：工作区候选路径若与当前固定用户目录或默认 OURO 用户目录重合，
不作为 workspace 来源扫描。关闭用户来源或切换 OURO home 后，这些目录也不会通过工作区扫描重新进入目录。
路径比较使用规范化绝对路径。

本地配置和运行实例在装配时绑定工作区。实时配置变更通过运行实例已绑定的技能来源发布。未指定发现来源的实例使用管理配置的目录。
显式 `skills.paths` 按各自的 `source` 归入 user 或 workspace。
两种作用域的相对路径分别以 `OURO_HOME` 和绑定的工作区为基准，绝对路径直接使用。

固定目录来源同时记录 Host origin 与 scope，并使用 `<origin>.<scope>` 稳定 id。当前 id 为：

- OURO：`ouro.user`、`ouro.workspace`；
- 开放/兼容 Host：`agents.user`、`agents.workspace`、`claude.user`、`claude.workspace`、
  `copilot.user`、`github.workspace`、`codex.user`、`codex.workspace`。

所有固定来源默认启用；`skills.disabled_sources` 只保存关闭项，因此可分别关闭 OURO 原生目录、其他 Host
目录以及 user/workspace scope。`skills.enabled=false` 是 Host 目录发现总开关。显式 `skills.paths` 各自使用
`enabled`，默认同样为 true。实时配置按保存顺序发布单项和来源策略，发布失败时只恢复本次改变的开关。
`scan_*` 粗粒度字段无效；来源开关必须使用稳定 source id，避免一个配置同时改变多个 scope。

插件 Skill 由启用插件的 Generation 提供，随该代次发布到不可变 Catalog，受插件授权、依赖和 execution contract 约束。
禁用插件时，宿主在同一 Catalog 事务中撤销该插件的 Skill 与其他贡献。Skill
目录策略不得只过滤插件包的一部分贡献，否则会制造与插件生命周期不一致的第二控制平面。

每个独立的 `SKILL.md` 位置都对应一个技能包。同一位置经多个 root 发现时合并为一项。
不同目录中的包可以使用相同名称，用户目录和工作区也可以包含同名文件夹。扫描受 depth 和 directory count 限制，忽略常见依赖
和缓存目录。发现时只读取 `SKILL.md` 的 frontmatter，catalog 只保留 metadata 投影，不读取完整正文或枚举资源目录。
资源目录遍历的剪枝与工作线程边界见[性能规格](performance.md#文件搜索与技能目录)。

运行实例在技能目录查询、接收显式技能引用和每轮模型请求准备时重新发现目录技能，应用当前来源配置，并与启用插件的
技能贡献合并。安装、更新、删除和启停策略在下一使用边界生效；没有定时轮询、文件监听或跨边界的发现结果缓存。
目录内容相同时复用现有 Extension Catalog。目录元数据变化时，框架原子发布技能列表和归属信息。
插件声明的贡献 id 标识所属插件中的贡献，技能文档提供展示名称。目录技能和插件技能可以同名。已发出的请求保持其绑定。
技能管理和发现配置的变更结果使用 `effective_from=next_request`；技能归档导入不要求重启 Host。

## Skills 管理

- install 支持本地目录和 Git URL。单个包自动选择，集合可用 `--all`、无歧义的名称或相对来源目录的文档路径选择，例如 `--skill team-review/SKILL.md`。
- 集合中的文档分别校验，`--all` 安装有效包并返回其他文档的诊断。复制时忽略 VCS 和缓存目录，检查符号链接、文件数量和总大小。包自身作为工作区时，复制范围排除位于包内的安装输出目录。
- 安装目标是所选作用域安装根下与来源文件夹同名的目录。已有包需要 `--force` 显式替换。安装、更新和移除拒绝以符号链接或 Windows 目录联接作为包目标。暂存、备份与待删除文件位于目标文件系统的私有工作目录，发现只列出正式包路径。
- 中央配置按目标目录关联来源、scope、包名、来源内的选择和 ref。按文档位置更新时直接查询该目标的安装记录。update 在获取来源后、发布前确认所选目标仍对应同一来源。目标已移除或改由其他来源管理时返回冲突。
- remove 可删除当前用户或工作区 OURO 原生根的安装目标。没有来源记录的原生目录需要 `--force`。
- show、update、remove 和 enable/disable 接受列出的 `SKILL.md` 路径，也接受无歧义的技能名。安装记录和单包开关按本机路径比较，Windows 上等价的大小写和分隔符拼写指向同一包。单包开关取 `skills.enabled_by_location` 的位置值，未指定位置值时按 `skills.disabled` 中的名称决定默认值。
- 实时管理按当前目录解释名称。`can_toggle` 表示包由当前配置发现，或在当前用户根、工作区根有安装记录。共享 `OURO_HOME` 的其他工作区保有各自的安装记录。仅由独立运行目录提供的包可查看详情，插件包通过所属插件管理。

## Prompt 注入

可供模型调用且未禁用的 Skills 在模型目录中各占一条，包含各自的 name、description 和 location。模型根据任务和描述选择具体位置，按需读取文档，并从文档所在目录解析资源和脚本。完整
`SKILL.md` 不在每次请求中展开；模型需要使用时再读取内容。

`ouro skills prompt --json` 的 `skill_count` 为本地预览中实际渲染的条目数。`disable-model-invocation` 控制模型目录，`user-invocable` 控制用户显式选择。菜单打开和输入提交各按当时的目录检查用户调用资格。

每轮模型请求使用当前技能目录，与用户是否显式 `@` 引用无关。会话中安装的技能在下一轮请求进入模型视口，
用户可直接用自然语言提出任务，由模型选择技能。

## TUI 显式引用

仅在输入框首位键入 `@` 可选择 `@skill`，也可输入 `@skill ` 进入技能列表。正文中、空白后或已有元素后的 `@` 不触发菜单。列表只提供已启用且允许用户调用的技能，
支持名称过滤、↑/↓ 导航、Space 多选和 Enter 确认；Esc 取消并恢复原草稿与光标。选择过程不发送消息或创建 Session。
与 `@file` 共用 CommandPopup、主题选择标记和原子编辑组件。列表按文档位置识别已加入草稿的包，同名包可分别选择。
每次打开 `@skill` 列表异步读取当前目录；本次菜单内的过滤、导航和多选只操作内存中的候选，不重复扫描。
关闭菜单或切换会话后，尚未完成的读取结果不再更新该菜单。
顶部常驻 `Skills` 标题，右侧固定以低亮度 `[x]` 显示已选数量，不占用列表条目。滚动、过滤无匹配时保留顶部行；无匹配但有已选技能时，Enter 仍添加全部所选技能。

选择后的技能以 `@名称` 独立元素显示，正文不包含显示标签。可以与多个文件引用混排，整体删除、撤销/重做，
并在草稿保存、会话切换、重启、发送失败、消息撤销和排队撤回时恢复引用身份、顺序与位置。

发送时按所选位置匹配当前可用条目，并读取该绝对路径上的完整 `SKILL.md`（包括 frontmatter）。Host 负责选择与读取，
不比较历史元数据、不验证技能是否变更，也不审查文档内容或要求正文非空。不存在、不可读取或不能解码的文件产生
明确加载错误。目录发现仍要求可解析的 name、description 等索引字段；启用状态和用户调用策略决定是否可选。

全部技能作为同一份直接用户输入保存指令，允许只有技能而无正文的输入，也允许与文件项、正文混排。
Python Host 通过 `skill_invocations` 传入 `ouro.core.input_content.InputSkillReference` 元组，整条输入的正文由 `prompt` 提供。
引用的 `location` 指定文档位置。仅给出 `name` 时按展示名称原文匹配，需要能唯一选中一个包。
引用按正文偏移排列，偏移可从 0 到正文长度（含末尾）。同一位置的技能与文件按 `order` 排列。
输入内容与交付模式独立：follow-up 在 Run 边界交付，steer 在模型请求准备时交付；空闲会话由待消费输入启动 Run。
Prompt Policy 逐一检查各技能，全部通过才接受整份输入。多个技能位于同一条用户消息的类型化内容块中；
存在文件时全部文件共用一条完整附件骨架，不为每个技能或文件创建骨架，也不逐项启动 Run。
排队保存同一输入及全部冻结指令，后续技能文件变化不改变已接受内容。

激活块保存 `SKILL.md` 的完整绝对路径与技能基目录，并将二者提供给模型；完整分支保留已冻结的激活块。
按消息 fork 和 `/edit #N` 恢复结构化技能元素。与附件一同重新提交时，按技能身份从当前可用目录重新激活。

显式激活的指令在所属 Run 的每次模型请求中保持完整可见。会话帧被压缩后，请求准备层从 canonical 激活块
恢复 user 角色的临时指令上下文，并计入预算与请求快照；它不依赖摘要内容，也不阻止同一 Run 内压缩旧帧。
仍在会话尾部的激活只使用原消息，不重复注入。需要恢复的激活由持久化压缩边界所属 Run 决定，
在下次压缩前保持稳定；切换 Run 或重建运行实例不移除已有前缀，也不重新加载技能正文。

## Observer 与 Prompt Policy

当前 Observer 包含 `runtime_event`、`context_prepared`、`tool_call_requested`、`tool_call_finished` 和
`run_finished` 五类类型化事实。handler 只能返回 `None`；它不改写 Context、工具参数、工具结果或 Run 状态。

Application 为每个 registration 建立独立有界 FIFO mailbox。生产点只做非阻塞 enqueue，不等待插件；慢、超时、异常或
满队列只隔离对应 observer/scope，并通过脱敏 `plugin_observer_failed` 诊断暴露。队列项持有精确 Catalog lease，直到
处理、丢弃或关闭时恰好释放一次。可靠事实仍以会话业务记录为准，Observer 是 at-most-once 进程内通知。
Runtime event 在业务提交和 Host sink 投递后先执行轻量 registration/type/controller 匹配；已知没有匹配
Observer 时不得构造脱敏冻结投影、获取额外 Catalog lease 或进入 dispatcher。Catalog 归属无法确定时保守执行完整路径。

`prompt_policies` 是独立的 fail-closed guard，检查 Host 路由后的用户提示并返回 `allow | deny`，不能改写提示。User plugin
必须声明 `sessions.prompt.inspect`。接收阶段拒绝不创建消息、队列输入或 Run；消费阶段拒绝保留已接受的队列输入。
Skill 激活正文和输入来源作为接受事实保留；模型决策使用当前 Catalog。完整契约见
[插件系统规格](plugins.md)。

## 插件注册边界

原生插件的包、安装、授权、运行时和贡献事务由
[插件系统规格](plugins.md)定义。插件是系统级模块，
只存在 builtin 与 user 来源；本规格中的 workspace roots 仅用于发现 Skills，不构成 workspace/project 插件。
本规格保留共享 registry 的共同扩展边界：

- 插件贡献经 owner-aware registry 原子发布与撤销（`replace_owner`/`unregister_owner`），单项冲突导致整组
  不发布；
- 插件不得使用 `builtin.*` 压缩策略 id；
- entrypoint 只在授权后由 generation runtime 加载，注册边界本身不 import 插件代码；
- 扩展能力不得重新建立一套绕过现有 ToolExecutor、类型化 Policy、Observer failure 和 durable Run 的平行执行路径。

## MCP 框架边界

MCP 是具有真实 transport、配置、状态机、工具转换、重连与关闭生命周期的客户端，完整契约见
[MCP 客户端规格](mcp.md)。本规格只保留 MCP 与 Skills/插件 contribution 的共同扩展边界。

## 插件扩展边界

插件的目标包模型、来源信任、权限确认、entrypoint/worker 生命周期、贡献事务、durable execution contract、
更新与回滚由[插件系统规格](plugins.md)定义。本规格继续作为当前 Skills、Observer、Prompt Policy 和
contribution 注册边界的事实来源。

## TUI 技能管理

技能列表按来源排序，同来源连续展示，不增加分组标题；插件贡献技能连续排列并标明所属插件。
列表不显示启停标签，禁用技能以低亮文字展示并保持可选。普通技能详情的简介栏展示 description，空一行后展示完整源文件路径，长路径自动换行；选项栏仅提供启停操作。
打开管理列表时，每个独立绑定的来源只读取一次。配置与运行实例共享本地目录时，一次扫描同时提供启用项和禁用项。
进入普通技能详情直接使用选中条目的简介和路径。插件技能进入所属插件详情。
启停成功后，当前详情及父列表显示已保存的状态。返回列表时重新读取目录，反映其间的文件或插件变化。
TUI 不提供技能检查操作。安装入口使用 `+ skill`，集合中的包可按名称或来源内的 `SKILL.md` 路径选择。

## 验收证据

- `tests/skills/test_skill_loader.py`
- `tests/skills/test_skill_manager.py`
- `tests/application/test_skill_activations.py`
- `tests/cli/test_skill_management_cli.py`
- `tests/core/test_observers.py`
- `tests/core/test_prompt_policies.py`
- `tests/plugins/test_plugin_system.py`
- `tests/mcp/test_manager.py`

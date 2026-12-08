# Skills 规格

## Agent Skills

每个 Skill 是包含 `SKILL.md` 的目录。作者提供指令和资源。OURO 负责发现文档、执行用户选择的管理操作，并把选中的指令交给 Agent。

| 用户意图 | 实现边界 | 可观察结果 |
| --- | --- | --- |
| 找到可用技能 | 目录扫描与插件声明共用文件头读取逻辑 | 每个可编目的包身份对应一条目录项。插件提供归属，文档提供名称和描述。 |
| 添加或替换包 | 用户或受托工具将包放入个人或项目技能目录 | 下次发现读取该位置的文档。 |
| 启用或禁用 | 目录包和活动插件包按身份保存开关 | 下一次选择使用新的候选集。 |
| 在请求中使用 | Harness 展示目录，显式引用在受理输入时读取原文 | 模型取得选中的指令和资源基目录，已受理的输入保留当时文本。 |

文件头只提取非空字符串 `name`、`description` 。名称可以重复或与文件夹名不同。
读取失败、YAML 无法解析或缺少必需索引字段时，发现结果给出文件位置与原因。许可证、工具声明、兼容性说明和自定义字段都随文档原文交付。
实际工具调用沿用 Harness 的工具权限。技能条目只保存调用所需字段和来源，插件的代次、摘要和执行契约归插件 Catalog 管理。

Python 调用方可用 `build_local_configuration(home, workspace=workspace).skills` 查询来源、包状态和诊断。实时 Host 在同一查询入口绑定已发布的插件声明。
文档的附加字段保存在 `ouro skills show <技能> --json` 的 `skill.content` 中。Python 调用方读取原文可用 `read_skill_document(entry)`，同时需要资源清单时使用 `load_skill_from_metadata(entry)`。

## Skills 发现

用户级 root：

- `OURO_HOME/skills`；
- 系统用户主目录下 `.agents`、`.claude`、`.codex` 的 skills 目录。

`OURO_HOME` 按显式 `home`（CLI 的 `--home`）、环境变量 `OURO_HOME`、`<user-home>/.ouro` 的顺序解析。
该选择只决定 OURO 原生用户技能目录，不改变其他 Host 的用户技能目录。发现 API 的显式 `user_home`
可单独指定其他 Host 的用户主目录；默认使用系统用户主目录，与 OURO home 独立。

工作区 root：

- `.ouro/skills`；
- `.agents`、`.claude`、`.codex` 的 skills 目录。

固定用户目录具有用户作用域：工作区候选路径若与当前固定用户目录或默认 OURO 用户目录重合，
不作为 workspace 来源扫描。关闭用户来源或切换 OURO home 后，这些目录也不会通过工作区扫描重新进入目录。
路径比较使用规范化绝对路径。

模型请求和显式技能引用按所属会话的工作区发现项目技能。TUI 的技能选择和管理使用同一工作区。新会话使用草稿选定的工作区，恢复会话使用已保存的工作区。草稿无工作区时只绑定全局来源。CLI 默认采用当前目录，传入 `--workspace PATH` 可查询指定项目。

嵌入 Host 通过 `RuntimeService(skill_directory=SkillDirectory(home, packages=(package,)))` 在会话的默认目录之外提供包。每个 `SkillPackage(directory, scope)` 声明一个包目录及其归属。项目级声明只在已选择的工作空间内生效。默认来源包含会话目录和活动插件声明。传入 `include_defaults=False` 时，仅使用接入方声明的包。

`skills.paths` 中用户路径相对于 `OURO_HOME` 解析，也可指定共享目录的绝对路径。工作区路径相对于会话工作区解析，只有位于该工作区内的配置路径才参与本次发现。

包身份由来源 scope 和直接子目录的文件夹名组成。固定用户目录使用 `ouro.user`、`codex.user` 等稳定 scope。项目 scope 在目录来源后附规范化工作区的文件 URI。自定义根的 scope 还包含根目录的文件 URI。`ouro skills roots --json` 返回实际路径与 scope，空目录和尚未创建的目录也会列出。

`skills.disabled_domains` 可包含 `agents`、`ouro`、`codex`、`claude`，`skills.disabled_granularities` 可包含 `global`、`project`。两个集合默认都为空。同一 home 共用这两组开关，先确定重叠根的归属，再取域和粒度都开启的目录。固定根优先于重复配置的根，固定用户根优先于项目根。附加目录按 OURO 域和其声明的粒度加载。插件声明独立于这两组目录设置。`skills.disabled_packages` 单独保存已关闭的包，例如 `[{"scope":"ouro.user","folder":"team-review"}]`。

旧配置使用 `ouro-upgrade --home <home> --check` 预览，去掉 `--check` 执行。目录设置直接迁移到同一 home 的所有现有及未来工作区。旧总开关关闭映射为两种粒度关闭；某一粒度的四域均关闭时关闭该粒度，剩余零散禁用映射为关闭相应域。指定工作区的例外依同一规则扩展。移除禁用的附加目录声明。旧插件来源禁用转换为已安装版本声明的单包偏好，新声明的文件夹使用默认值。已有包身份保留。旧名称和位置偏好才需要查找已知包，位置优先。原文件随升级备份，报告列出新设置、移除的声明、无法归属的来源和包。

插件 Skill 由启用插件的 Generation 提供，与同代的其他贡献一同发布和撤销。插件授权、依赖和发布规则见[插件系统规格](plugins.md)。

每个根只枚举直接子目录，并读取其中 `SKILL.md` 的文件头。相同身份与位置的重复声明合并。同一身份指向多个位置时，诊断列出相关位置并排除该身份。不同身份可以有相同的展示名称。正文与资源在显式读取时加载。个人数据归档继续按原有包边界遍历，可以备份嵌套包和文件头损坏的包。
资源目录遍历的剪枝与工作线程边界见[性能规格](performance.md#文件搜索与技能目录)。

运行实例在技能目录查询、接收显式技能引用和每轮模型请求准备时重新发现目录技能，应用当前来源配置，并与启用插件的
技能贡献合并。安装、更新、删除和启停策略在下一使用边界生效；没有定时轮询、文件监听或跨边界的发现结果缓存。
Extension Catalog 提供插件已校验的包目录声明。浏览目录使用当前发布的声明，显式输入和模型请求分别使用该操作已有的插件快照。Host 将声明绑定为 `plugin:<插件 ID>` 来源，Skill 系统与本地目录包一起按身份编目，并在管理视图中列出文档问题。插件根包（`./SKILL.md`）以插件 ID 作为逻辑文件夹名，安装目录中的版本摘要不参与包身份。贡献 ID 仅用于插件索引。升级后同一插件内同名文件夹沿用包开关，已发出的请求保留原目录片段。
技能管理和发现配置的变更结果使用 `effective_from=next_request`；技能归档导入不要求重启 Host。

## Skills 管理

- 通过 `ouro skills roots` 查看实际目录。用户或受托的工具维护包文件，OURO 在选定来源中编目并保存启停偏好。旧配置中的 `skills.installed` 不参与发现和管理。
- `ouro skills validate` 报告加载问题。JSON 中的 `valid` 表示选定范围至少有一个可编目包且扫描完整、没有加载错误。
- `show`、`enable`、`disable` 按包文件夹名寻址，默认 scope 为 `ouro.user`。对项目、第三方或插件包传入 `--scope SCOPE`。缺失包的错误同时给出 scope 与文件夹名。`validate` 也可直接接受包文档或目录路径。
- `roots/list/prompt/validate` 的 `--scope` 只查询该来源。普通 CLI 查询使用文件系统，显式查询 `plugin:<插件 ID>` 时，从本地 Host 取得活动插件声明。插件来源的路径是实际声明的各个包目录。
- 修改文档的展示名称、原地更新，或移动 OURO 用户 home 后，同一身份沿用偏好。重命名包文件夹或切换到另一个项目 scope 后按新身份处理。Windows 按路径的大小写等价规则匹配文件夹名。

## Prompt 注入

可供模型调用且未禁用的 Skills 在 `<available_skills>` 中各占一行，从行首写作 `<skill name="名称" path="SKILL.md 路径">描述</skill>`。多行描述以空格连接。模型根据描述选择技能，按需读取 `path` 指向的文档，并从文档所在目录解析资源和脚本。

`ouro skills list` 和 `prompt` 展示本地目录，默认 JSON 的 `scope` 为 `directories`，显式查询时返回所选 scope。`skill_count` 统计预览中实际渲染的条目。运行中的 Agent 与 TUI 使用合并了活动插件贡献的目录。模型目录和引用菜单使用相同的启用集合。`disable-model-invocation` 和 `user-invocable` 作为作者字段随原文交付。

每轮模型请求使用当前技能目录，与用户是否显式 `@` 引用无关。会话中安装的技能在下一轮请求进入模型视口，
用户可直接用自然语言提出任务，由模型选择技能。

系统提示先包含基础与个人追加指令，随后按顺序拼接技能目录、当前 Agent 指令和其他系统提示片段。本轮转向输入的来源历史预算与模型请求共用已绑定的本地提示上下文。压缩前后使用同一份请求提示。

## TUI 显式引用

仅在输入框首位键入 `@` 可选择 `@skill`，也可输入 `@skill ` 进入技能列表。正文中、空白后或已有元素后的 `@` 不触发菜单。列表只提供已启用的技能，
支持名称过滤、↑/↓ 导航、Space 多选和 Enter 确认；Esc 取消并恢复原草稿与光标。选择过程不发送消息或创建 Session。
与 `@file` 共用 CommandPopup、主题选择标记和原子编辑组件。列表按来源 scope 和文件夹名识别已加入草稿的包，同名包可分别选择。
每次打开 `@skill` 列表异步读取当前目录；本次菜单内的过滤、导航和多选只操作内存中的候选，不重复扫描。
关闭菜单或切换会话后，尚未完成的读取结果不再更新该菜单。
顶部常驻 `Skills` 标题，右侧固定以低亮度 `[x]` 显示已选数量，不占用列表条目。滚动、过滤无匹配时保留顶部行；无匹配但有已选技能时，Enter 仍添加全部所选技能。

选择后的技能以 `@名称` 独立元素显示，正文不包含显示标签。可以与多个文件引用混排，整体删除、撤销/重做，
并在草稿保存、会话切换、重启、发送失败、消息撤销和排队撤回时恢复引用身份、顺序与位置。

提交时按所属会话的工作空间和活动来源解析包身份，并读取当前 `SKILL.md` 全文。来源或包已停用、包缺失、身份冲突、文档不可读，或某项 Prompt Policy 拒绝时，整条输入保留在草稿，队列不写入任何部分。

全部技能作为同一份直接用户输入保存指令，允许只有技能而无正文的输入，也允许与文件项、正文混排。
Python Host 通过 `skill_invocations` 传入 `ouro.core.input_content.InputSkillReference` 元组，整条输入的正文由 `prompt` 提供。
新引用使用 `InputSkillReference(name=label, package=SkillPackageId(scope=scope, folder=folder))`。旧草稿有 `location` 时按原路径匹配，包括旧版记录的包目录链接目标，只有 `name` 时要求该名称在会话可用包中唯一。恢复草稿时把唯一匹配项绑定到包身份。无法匹配的引用保留在原位置，界面显示原因。旧消息仍按保存的原文读取，编辑与撤回保留可重新提交的引用。
引用按正文偏移排列，偏移可从 0 到正文长度（含末尾）。同一位置的技能与文件按 `order` 排列。
输入内容与交付模式独立：follow-up 在 Run 边界交付，steer 在模型请求准备时交付；空闲会话由待消费输入启动 Run。
已配置的 Prompt Policy 逐一检查各技能，全部通过才受理整份输入。策略契约见[插件输入策略](plugins.md#103-prompt-policy)。
多个技能位于同一条用户消息的类型化内容块中；
存在文件时全部文件共用一条完整附件骨架，不为每个技能或文件创建骨架，也不逐项启动 Run。
排队保存同一输入及全部冻结指令，后续技能文件变化不改变已接受内容。

激活块保存 `SKILL.md` 的完整绝对路径与技能基目录，并将二者提供给模型；完整分支保留已冻结的激活块。
按消息 fork 和 `/edit #N` 恢复结构化技能元素。与附件一同重新提交时，按技能身份从当前可用目录重新激活。

已受理的输入随队列和会话历史保存当时的正文、文档位置和资源基目录。重试相同输入 ID 时按原包身份和顺序匹配收据。编辑重发使用新的输入 ID，在当前会话中重新读取文档。

压缩按普通用户消息处理显式激活。未覆盖的历史保留原消息，已覆盖部分由摘要传递。旧会话中的激活块仍可直接读取原文，旧压缩记录沿用原有覆盖范围。

## TUI 技能管理

`Skill sources` 页仅包含四个域开关和两个粒度开关。通过 `ouro skills roots` 查看实际目录，在现有 `Manage skills` 列表查看包状态及诊断。每个新包默认开启，单独关闭后以 Disabled 保留在 TUI 管理列表和 CLI 的 `skills list` 中，可原地重新启用。CLI 的 `--enabled-only` 按可用性筛选。域或粒度重新开启后原单包偏好继续生效。

技能列表按来源排序，同来源连续展示，不增加分组标题；插件贡献技能连续排列并标明所属插件。
已关闭的包带 Disabled 标记，以低亮文字展示并保持可选。普通技能详情的简介栏展示 description，空一行后展示完整源文件路径，长路径自动换行；选项栏仅提供启停操作。
打开管理列表时，一次工作区目录扫描同时提供启用项和禁用项。
目录和插件技能的详情都展示选中包的简介与路径，并提供独立的启停操作。管理列表展示无法编目的文档位置和原因。
启停成功后，当前详情及父列表显示已保存的状态。返回列表时重新读取目录，反映其间的文件或插件变化。

## 验收证据

- `tests/skills/test_skill_loader.py`
- `tests/skills/test_skill_manager.py`
- `tests/application/test_skill_activations.py`
- `tests/cli/test_skill_management_cli.py`
- `tests/plugins/test_plugin_system.py`
- `tests/application/test_data_transfer.py`
- `tests/tui/app/test_skills.py`
- `tests/tui/test_controller.py::test_workspace_skills_follow_drafts_selected_and_restored_sessions`

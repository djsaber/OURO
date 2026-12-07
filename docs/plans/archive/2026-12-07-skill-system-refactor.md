# OURO Skill 系统重构计划

归档日期为 2026-12-07。

目标契约见[Skill 系统设计](../../design/skill-system.md)。以下调用链核对至 `66ef692`。先撤掉已退役的文件写入入口，再统一包身份、来源和可见性，最后切换会话引用并移除专用历史逻辑。每一步都通过产品入口验收。

## 重构基线的调用链与改动落点

| 用户用例 | `66ef692` 的调用链 | 计划中的变化 |
|---|---|---|
| 安装、更新、卸载 | CLI 的 `_skills_command` 经 `ConfigurationFacade` 调用 `SkillManager`。TUI 的 `skills.install` 经 `SkillInstallScreen`、controller 和 `LiveConfigurationService` 调用同一管理器。 | 整条安装链退役。`ouro skills roots` 提供实际目录，技能详情提供所选包的文档路径。手工放包或由 `skill-installer` 写入即可触发下一次发现。[CLI 分发](../../../ouro/cli/dispatch.py) · [TUI 工作流](../../../ouro/tui/features/configuration/workflows.py) · [基线管理器](https://github.com/djsaber/OURO/blob/66ef692/ouro/skills/manager.py) |
| 查看与启停 | 离线 CLI 从 `build_local_configuration` 取得 `SkillManager`。TUI 管理页从 `LocalApplication.configuration_changes` 取得目录和插件投影。列表/详情还读安装记录，运行中的插件包只能跳转到插件页。 | 两个入口共用目录与包查询，通过域、粒度选择发现范围，按包身份修改单包状态。CLI 列出实际目录，TUI 管理列表显示关闭的包和诊断，菜单与模型只取可用包。[离线装配](../../../ouro/local_configuration.py) · [管理门面](../../../ouro/application/configuration/facade.py) · [实时管理](../../../ouro/application/configuration/live.py) |
| 模型发现与加载 | `RuntimeService._prompt_for_run` 从本轮插件快照取 `skills`，`RuntimeHostBindings.skill_entries` 按文档路径合并本地和插件条目，提示词渲染器再筛模型调用字段。模型用普通文件工具读正文。 | Host 绑定来源，Skill 按包身份编目并产生同一份可用集合。保留模型按需读取和本轮提示复用。[Host 合并点](../../../ouro/application/runtime/resources.py) · [请求入口](../../../ouro/application/runtime/service.py) · [提示词投影](../../../ouro/prompts/__init__.py) |
| 显式引用与历史 | 选择器保存 `name/location`。`InputAdmissionService.materialize` 解析引用，`_checked_user_input` 检查策略，已受理输入持有 `SkillActivationContent`。压缩另存消息 ID，请求准备阶段回填原文。 | 改草稿寻址，沿用提交时固定正文、排队与重试。移除压缩后的 Skill 专用回填。[选择器](../../../ouro/tui/composer/skill_picker.py) · [输入受理](../../../ouro/application/inputs/admission.py) · [压缩](../../../ouro/application/context/compaction.py) |
| 个人数据备份与恢复 | `DataTransferService` 单独调用 `ouro.transfer.skills`。归档导入复用包暂存、发布和失败回退，成功后还清除旧安装来源。 | 保留数据传输的独立契约，仅解除对安装台账和运行时递归扫描的依赖。[归档实现](../../../ouro/transfer/skills.py) · [数据传输规格](../../specs/data-transfer.md) |

## 1. 撤下原生安装入口并拆出归档依赖

- **直接删除安装专用入口。** 在 `ouro/cli/parsers/skills.py`、`dispatch.py` 和 `cli/skills.py` 移除 `skills install/update/remove` 的注册、分发及处理函数。删除 TUI 的 `skills.install` 动作、`ConfigurationWorkflows` 中的安装流程、controller 对应方法、`TuiSkillInstallConfiguration`，以及仅承载 `SkillInstallScreen` 的 `ouro/tui/features/configuration/skills.py`。同步删除离线门面的 `install_skills/update_skill/remove_skill` 和实时管理的 `install_skills`。`update_skill_discovery` 是启停配置入口，继续使用。
- **删除安装专用实现。** 移除 `SkillManager.install/update/remove`、`installations/installed_at` 及其 Git 来源解析、集合选择、复制、替换和删除辅助逻辑。删除 `ManagedSkillRecord`、`SkillInstallRecords`、安装记录查询/写入、`ManagedSkillView` 及列表/详情的 `managed/install` 投影。配置中已有的 `skills.installed` 不再参与运行时读取，移除功能时不触碰包文件。
- **先迁调用方，再删共享类型。** `set_enabled` 也返回 `SkillManagementResult` 和 `ManagedSkillResult`。先让启停返回选中包的状态和现有配置变更结果，再删这组结果类型、对应 DTO 和 `ouro.skills` 导出。`manager.py` 此时仍承载 `catalog/find/set_enabled`，在第 2、4 步迁完读写入口后才可整文件删除。`SkillInstallScope` 在原生根计算处也有引用，改用目录来源类型。
- **保留归档恢复。** 移除 `import_skills` 中的 `forget_installs` 及其配置依赖。保留归档写入的现有互斥、链接检查、执行位、批量发布和失败回退。`skills/storage.py` 暂由归档和旧 loader 共用。第 2 步切到浅扫、验证暂存与备份目录不会进入候选后，将剩余发布逻辑收进 `ouro/transfer` 并删除旧文件。归档仍可备份文件头损坏的包。

**验收。** `ouro skills --help` 中移除三个写入命令，TUI 操作菜单移除 `+ skill`。在带旧安装记录和手工包的 home 执行 `roots/list/show/disable`，读取和启停成功且包文件仍在。用既有归档恢复两个包，在第二个包发布时注入失败，原文件和启停偏好均保留。仅为退役安装功能服务的测试随入口删除；在运行时测试中，改用临时目录写包替代 `SkillManager.install`。[CLI 用例](../../../tests/cli/test_skill_management_cli.py) · [混合管理用例](../../../tests/skills/test_skill_manager.py) · [归档回归](../../../tests/application/test_data_transfer.py)

## 2. 统一包身份、文件系统发现和启停偏好

- 为 `ouro/skills/models.py` 的目录项增加 `(scope, 文件夹名)`。把与 `InputSkillReference` 共用的身份值放在 `ouro/core` 的输入契约旁，目录项和 UI 引用该值，配置边界负责其落盘表示。来源显示名、文档 `name` 和当前文件位置分别供界面、模型和读取使用。用户来源使用固定来源标识，工作空间来源带规范化工作空间路径和目录来源，插件来源使用稳定插件 ID。
- 在 `skills/context.py` 复用现有 home/workspace 解析和固定用户根优先规则。先绑定根的唯一归属，再应用该域和粒度的共享开关。来源列表独立于候选包，空、尚未创建或已关闭的根都能展示实际路径。显式配置的共享根仍可作为 Host 来源，按所属范围及根位置区分。会话使用保存的工作空间，离线命令使用其自身上下文。
- 在 `skills/loader.py` 将运行时发现改为枚举根的直接子目录。`parser.py` 只索引 UTF-8 文件头中的非空 `name/description`，读取正文时保留全部字段。相同身份和位置的重复声明去重，同一身份指向不同位置时记录冲突并排除该身份。相同名称、不同身份的包分别可见。归档所需的旧包边界遍历留在传输适配器，目录发现不再依赖扫描深度、遍历数量或资源清单。
- 可用性在编目处判定一次。同步去掉模型、DTO、提示词与 TUI 上的 `user_invocable/disable_model_invocation` 分支，以及提交端的 `not_user_invocable` 拒绝。关闭包仍可在管理页操作。`config/skills.py` 用现有原子配置更新机制维护关闭的域、粒度和包身份，保留同一配置文件里的其他设置。[索引与发现](../../../ouro/skills/loader.py) · [来源装配](../../../ouro/skills/context.py) · [现有偏好](../../../ouro/config/skills.py)

**旧配置的转换。** 在离线升级边界一次转换。同一 home 的目录规则直接写为共享开关，覆盖现有和未来项目。旧总开关关闭映射为同时关闭 Global 和 Project。某一粒度的四个域均关闭时关闭该粒度，剩余零散来源关闭映射到相应域。指定工作空间的例外也遵循同一规则，升级报告列出旧选择和扩大作用范围的结果。旧附加目录声明的禁用转为移除对应声明。旧插件来源禁用转换为已安装版本声明的包身份，未安装的插件在报告中列出。旧包身份直接保留；只有旧名称和位置偏好需要查找包，然后沿用位置优先于名称的规则。报告无法归属的项目，备份保留原始配置。

**验收。** 空用户根、空项目根均有路径。`OURO_HOME=B/.ouro` 时同一根只属用户来源，关闭后两处都隐藏。有效包与坏包并排时，只有坏包产生带路径和原因的诊断，修好后下次可见；更深层示例不会成为额外候选。带两种旧调用字段的包在模型和菜单同步显隐。验证旧名称禁用、位置显式启用、同名异源、并发修改两个包及配置写失败的可观察结果。[发现回归](../../../tests/skills/test_skill_loader.py) · [来源配置回归](../../../tests/cli/test_skill_source_config_commands.py)

## 3. 让插件提供声明，由 Host 绑定本次来源

- `PluginSkillResourceAdapter._prepare` 当前递归寻找文档、解析文件头，并可因必需包无效而使整个插件准备失败。改为返回已校验归属的包目录、插件 ID 及插件目录自身使用的贡献 ID。声明为 `SKILL.md` 时取父目录，声明为目录时直接使用该目录。插件侧保留清单路径归属和链接边界检查，文档缺失、不可读或文件头无效由 Skill 编目报告。同步检查安装校验，区分非法声明路径与合法目录下的坏文档。[插件资源准备](../../../ouro/plugins/lifecycle/generation_resources.py) · [安装路径校验](../../../ouro/plugins/installation/package.py)
- 把 `contributions` 下的准备、清单、投影及 `catalog/snapshot.py` 从 `SkillMetadata` 改为插件包声明。保留贡献 ID 对插件清单的作用，把技能身份交给 Host 与技能系统计算。移除按文档位置覆盖前项的合并方式，避免在判断身份冲突前丢掉候选。工具等其他贡献继续使用既有插件生命周期。[贡献清单](../../../ouro/plugins/contributions/inventory.py) · [插件快照](../../../ouro/plugins/catalog/snapshot.py)
- 在 `RuntimeHostBindings` 集中接线。菜单取得当前发布的声明，输入受理和模型请求分别使用该操作已有的插件快照，与其工作空间来源一起编目。`RuntimeService._prompt_for_run` 每个新请求生成目录片段，预算、压缩和实际发送复用该片段。整理 `LocalApplication.configuration_changes` 中通过 `isinstance(SkillDirectory)` 选择两条合并路径的分支。嵌入式 Host 在组合根明确选择补充默认来源或完全提供来源；迁移 `RuntimeService(skills=..., skill_catalog_resolver=...)` 的现有接入与示例，统一走绑定后的目录。仅文件系统的 Host 可独立运行。

**验收。** 用一个同时声明工具和技能的插件通过真实插件入口启用。损坏文档头时管理页报该包问题，同插件工具仍可调用，修好后下一次可见。仅关闭其包保留工具和同名用户包。插件升级后同 ID、同文件夹沿用偏好，停用插件后下一请求撤回贡献。分别验证无插件、补充默认来源、完全替换来源三种装配。在两个模型请求之间改写描述，第二个请求的目录使用新描述，第一个请求的快照保留原描述。[插件集成用例](../../../tests/plugins/test_plugin_system.py) · [Host 与请求用例](../../../tests/application/test_skill_activations.py)

## 4. 收敛 CLI、管理页与引用菜单

- `roots/list/show/enable/disable` 分别调用来源查询、包查询与偏好写入。`show/enable/disable` 的裸参数是 OURO 用户 scope 下的**文件夹名**，其他来源显式传 `--scope`，其值可从来源列表取得。目标缺失时报告来源和文件夹名。离线 CLI 今天只装配文件系统；针对显式插件 scope，通过本地 Host 取得已启用插件的声明，普通目录查询仍可独立运行。已有 `prompt/validate` 作为只读视图复用同一编目与诊断规则，显式查看包详情才读取正文或列出资源。
- `configuration/views.py` 从本次 Host 绑定构建来源视图，替代固定来源常量生成的管理列表。TUI 读取和修改加载开关时只访问配置。包列表和详情使用当前会话绑定的来源。TUI 的 `Skill sources` 只列域和粒度两组开关。实际根目录和加载状态由 `ouro skills roots` 展示，包状态和问题在现有 `Manage skills` 中展示，包开关只写偏好，插件包详情也可直接启停。重名时展示来源。保留菜单打开时一次读取、过滤多选复用，以及取消或切换会话后丢弃过期菜单结果。最后撤销 `SkillManager` 余下接线和无调用的包装函数。[CLI](../../../ouro/cli/skills.py) · [管理视图](../../../ouro/application/configuration/views.py) · [TUI 工作流](../../../ouro/tui/features/configuration/workflows.py)

**验收。** 从 A 启动，选择 B，重启后从 C 恢复 B。CLI 的 `skills roots --workspace B` 显示 B 的实际目录，TUI 技能管理列表可看到其中的有效包和诊断；未选择工作空间的草稿只列全局来源。按展示路径手动放入项目包，再让 Agent 通过 `skill-installer` 向自定义 home 的用户根添加另一包，检查菜单、下一请求和真实文档读取。自动测试可用受控文件写入复现结果，真实 Agent 添加单独记为手工验收。用户和项目各有 `review` 时，默认命令只改用户版，显式 scope 可改单一项目版。域或粒度关开后，各会话沿用同一加载设置，原有单包偏好和文件保留。[CLI 管理用例](../../../tests/cli/test_skill_management_cli.py) · [TUI 入口](../../../tests/tui/app/test_skills.py) · [工作空间与恢复](../../../tests/tui/test_controller.py)

## 5. 用包身份受理输入，让普通会话历史负责恢复

- 在同一步切换 `app.py`、`controller.py`、`composer/skill_picker.py` 和 `InputSkillReference`。菜单用包身份去重，草稿、撤回和消息编辑携带该身份，保留标签、`text_offset` 与 `order`。`resolve_user_activation` 在提交时按身份查询本次可用包，依序读取全文与位置。保留已有逐项 Prompt Policy 检查和整条提交边界。受理结果保存正文和资源基目录，`same_skill_selections` 及收据重试按原提交身份和次序匹配，包已经移除也能复用已接受结果。[输入元素](../../../ouro/core/input_content.py) · [受理解析](../../../ouro/application/inputs/skills.py) · [收据与队列](../../../ouro/application/inputs/queue.py)
- 旧草稿只有 `location/name`。读取旧形态时在所属会话内匹配唯一候选；有位置时按原位置匹配，兼容旧版记录的链接目标路径，失效或歧义则保留可编辑引用并指出原因。旧已受理输入和 `SkillActivationContent` 直接使用保存的正文。保留已有消息块及 Provider 投影以支持旧会话、混排附件和编辑。[草稿存储](../../../ouro/tui/composer/drafts.py) · [消息模型](../../../ouro/core/messages.py)
- 从 `application/context/compaction.py` 移除专门收集 `retained_skill_message_ids` 的逻辑，从 `preparation.py` 移除 `compacted_skill_messages` 回填。同步收敛 `core/compaction.py` 的引用校验及 `application/sessions/history.py` 的分支映射。已压缩内容由普通摘要承载，未压缩正文仍在原消息。用已有存储格式验证旧压缩记录可读；若需要变更记录版本，通过现有 `ouro_upgrade` 的文件与 SQLite 路径转换旧记录，保留原消息、一般压缩边界及请求快照。

**验收。** 两个同名包与文件混排，提交前修改其中一个，受理后再改写、停用或删除。分别以 `follow_up` 和 `steer` 交付，断言本次输入在 Provider 消息中只出现一次，顺序和正文与受理时一致。提交前缺包或策略拒绝第二个引用时，整条输入留在草稿，队列没有新增项。重试同一输入复用已接受内容，编辑重发按新输入解析。用 TUI 草稿存储恢复旧引用，用文件和 SQLite 后端恢复已排队输入和带旧压缩记录的会话。删除原包后检查实际 Provider 输入：未压缩的原消息仍带受理时正文，压缩后只由普通摘要和保留的历史传递内容，新目录中没有该包。[显式激活回归](../../../tests/application/test_skill_activations.py) · [TUI 引用](../../../tests/tui/test_skill_references.py) · [压缩与持久化](../../../tests/sessions/test_compaction_commits.py)

## 共享加载开关的实施与回归

1. 在同一份 skills 配置中原子更新 `disabled_domains` 和 `disabled_granularities`，无配置时所有开关和新发现的包默认开启。只向 `disabled_packages` 写入单独关闭的 `(scope, folder)`。切换加载规则只写目录配置。升级同时识别旧版来源名和带工作空间路径的 `disabled_scopes`；只迁移目录开关时无需枚举会话。
2. 默认根限定为 Agents、OURO、Codex 和 Claude Code 各自的 Global、Project。附加目录归 OURO，Host 直接声明的插件包按插件生命周期及包偏好处理。当前会话只决定项目路径，同路径先确定唯一归属，再按域与粒度的交集发现包。
3. CLI 通过 `config skills --enable-domain/--disable-domain` 和 `--enable-granularity/--disable-granularity` 修改设置。TUI 的 `Skill sources` 仅展示两组共六个开关。逐包操作和诊断使用已有技能管理列表，查看目录使用 `ouro skills roots`。CLI 的 `skills list` 和 TUI 管理列表均展示发现范围内所有有效包及其状态；TUI 中已关闭的包仍可选中并重新开启。CLI 的 `--enabled-only`、模型目录和引用菜单只列可用包。两端调用同一管理用例。
4. 验证无配置时六个开关及新包的默认值，在两端按来源启停同名包并核对实际可见性。验证两组设置的组合、重叠目录归属、单包偏好在关开后的保留。从另一工作目录恢复旧会话，并打开全新项目，核对路径与共用开关。分别通过 CLI 和 TUI 改设置，确认配置页只有四个域和两个粒度，随后对照下一请求的模型目录、重新打开的引用菜单和管理列表中的单包偏好。

## 整合与交付

阶段回归使用 `uv run --frozen pytest -q` 加下表的测试目标。实现时随对应步骤更新 [Skills 规格](../../specs/skills.md)、[使用指南](../../guides/skills.md)、数据传输说明及对外接口变更记录。

| 步骤 | 定向测试目标 |
|---|---|
| 1 | `tests/cli/test_skill_management_cli.py tests/tui/app/test_skills.py tests/application/test_data_transfer.py` |
| 2 | `tests/skills/test_skill_loader.py tests/cli/test_skill_source_config_commands.py`，以及对应的旧配置转换用例 |
| 3 | `tests/plugins/test_plugin_system.py -k skill`，另跑 `tests/application/test_local_application.py tests/application/test_skill_activations.py` |
| 4 | `tests/cli/test_skill_management_cli.py tests/tui/app/test_skills.py tests/tui/test_controller.py -k skill` |
| 5 | `tests/tui/test_skill_references.py tests/application/test_skill_activations.py tests/application/test_run_compaction.py tests/sessions/test_compaction_commits.py tests/upgrade` |

保留对错误归属、旧数据恢复和文件所有权的行为断言，移除仅证明旧安装流程、递归发现或强制回填原文的断言。`dev/benchmarks/skill_catalog.py` 的嵌套目录和按位置引用样本同步换为新契约，核实普通请求只读文件头，菜单内过滤不重复扫描。

最后按[Skill 系统设计](../../design/skill-system.md)逐项核对 CLI、TUI、Provider 输入和磁盘状态。执行[贡献指南](../../../CONTRIBUTING.md)的完整测试、静态检查、构建及基础版和 themes 版安装冒烟，分别记录实际通过的平台和仍待实机验证的场景。

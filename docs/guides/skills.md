# 配置工具、指令与 Skills

工作空间用于解析相对路径和提供默认工作目录；工具调用由权限和审批控制，文件与网络访问由宿主环境和外部服务决定。

个性化基础 / 追加提示词见[配置文件指南](configuration.md)。下例中的 Provider、Endpoint 和 Skill 标识须替换为实际目录中的值。

```bash
# Shell 工具名取决于宿主检测结果；Windows 通常为 PowerShell，POSIX 通常为 Bash
uv run --frozen ouro config permissions --home ./.ouro-dev --tool PowerShell --mode approval
uv run --frozen ouro config permissions --home ./.ouro-dev --tool Write --mode deny
uv run --frozen ouro config permissions --home ./.ouro-dev --plugin dev.example.plugin --mode approval
uv run --frozen ouro config tool-execution --home ./.ouro-dev --mode parallel --max-concurrency 4 \
  --max-output-chars 100000
uv run --frozen ouro config queued-inputs --home ./.ouro-dev --consumption-mode all-at-once
uv run --frozen ouro config run-budget --home ./.ouro-dev --max-model-rounds 50
uv run --frozen ouro config compaction --home ./.ouro-dev --provider <provider_id> --endpoint <endpoint_id>
uv run --frozen ouro config skills --home ./.ouro-dev --disable-domain codex --disable-granularity project

uv run --frozen ouro skills list --home ./.ouro-dev
uv run --frozen ouro skills show pdf --home ./.ouro-dev
uv run --frozen ouro skills roots --home ./.ouro-dev
uv run --frozen ouro skills validate ./path/to/skill --json
uv run --frozen ouro skills disable package-folder --home ./.ouro-dev
```

默认启用的 `dev.ouro.agent_context` 内置插件会在每次模型请求时加载开放规范的 `AGENTS.md`：依次读取
`<user-home>/.agents/AGENTS.md`、`OURO_HOME/AGENTS.md`，再从 Git 项目根目录到当前 Session workspace
逐层拼接 `AGENTS.md`。越靠后的项目规则越具体并在冲突时优先；合计上限为 32 KiB。没有 Git 根时不会向
workspace 外继续搜索。该机制只接受 `AGENTS.md`，不会把产品私有的 `CLAUDE.md`、`GEMINI.md`，或具有不同
生命周期的 `MEMORY.md`、`SYSTEM.md`、`SKILL.md` 当作别名。Agent Context 将这些规则和运行环境信息依次追加到当前请求的系统提示词。

Skills 使用标准 `SKILL.md` YAML frontmatter。用户级原生目录是 `OURO_HOME/skills`，工作区原生目录是
`<会话工作区>/.ouro/skills`。把含有 `SKILL.md` 的包放进该目录，下次打开 `@skill` 或发送请求即可使用。OURO 也可扫描 `.agents`、`.claude` 和 `.codex` 的 Skills 目录。
`--home` 优先于环境变量 `OURO_HOME`，默认目录为 `<user-home>/.ouro`。自定义 home 只切换 OURO 的
用户技能目录；Codex、Claude 等仍从系统用户主目录下的各自目录发现。默认 OURO 用户目录不会因启动目录
恰好是系统用户主目录而作为工作区来源加载。同一路径同时属于用户目录和工作区候选目录时，保留用户作用域。
需要额外共享目录时使用 `skills.paths`。完整路径规则见[Skills 发现规格](../specs/skills.md#skills-发现)。

将包文件夹放在技能根目录的第一层。每个包含 `SKILL.md` 的直接子目录都是一个包。例如 `team-review` 和 `personal-review` 都可以声明 `name: review`。
将所需的包文件夹放到 `ouro skills roots` 列出的个人或项目目录，或让 Agent 通过 `skill-installer` 写入选定目录。
模型可看到两份描述和各自的文档位置。CLI 用文件夹名查看和启停包，例如 `ouro skills disable team-review` 关闭 OURO 用户目录里的那一份。

在其他项目上下文操作时，先运行 `ouro skills roots --workspace PATH`，复制目标来源的完整 scope，再运行 `ouro skills show team-review --workspace PATH --scope "SCOPE"`。`skills list` 默认列出发现范围内所有包及启停状态，`--enabled-only` 只列可用包。每个新发现的有效包默认开启。TUI 将单独关闭的包标为 Disabled，可选中该项重新启用。

`list` 和 `prompt` 可离线查看目录来源。要查看当前 Agent 连同活动插件提供的技能，在 TUI 打开 `Manage skills`。
用 `--scope plugin:<插件 ID>` 可从 CLI 查询已启用插件的声明。升级保留同一 scope 和文件夹名的启停开关。加载失败时，诊断指出无法读取的文件或缺少的索引字段。`skills validate` 可以对同一来源单独运行发现。
许可证、工具说明和自定义字段可在 `skills show` 的完整原文中查看。

用 `ouro config skills --json` 查看加载设置和当前工作区的实际目录。在 TUI 的 `Actions > Skill sources` 中可切换四个域（Agents、OURO、Codex、Claude Code），以及 Global 和 Project 两个粒度。域与粒度同时开启时，对应目录参与加载。此配置页只包含两组开关。`Manage skills` 展示包状态与诊断，`ouro skills roots --workspace PATH` 列出指定工作区的实际目录。CLI 支持 `--enable-domain`、`--disable-domain`、`--enable-granularity` 和 `--disable-granularity`。同一 home 的所有工作区共用这些设置，Project 的路径随当前会话变化。域或粒度重新开启时沿用原单包偏好。插件声明仍由插件和单包开关管理。

旧配置可用 `ouro-upgrade --home <home> --check` 预览，去掉 `--check` 执行。报告列出旧来源、转换后的共享开关和未匹配项。某一项目独有的来源关闭会扩大到其他项目，零散的目录关闭也可能同时影响该域的用户目录和项目目录。新项目直接沿用转换结果。

TUI 中按 `Ctrl+S` 或在 Actions 选择 `Manage skills` 浏览技能。列表按来源连续排列，右侧展示来源。已关闭的包带 Disabled 标记，仍可进入详情并重新启用。普通技能详情展示介绍和 `SKILL.md` 完整路径。点击同名技能时，启停操作只作用于所选来源中的包。切换或恢复会话后，列表随会话的工作区切换，用户技能和活动插件的技能继续可用。
在技能详情关闭插件包后，同一插件的工具仍然可用。升级插件后，同一插件 ID 下沿用原文件夹名的包会保留开关。

在 TUI 输入框首位输入 `@skill ` 选择技能：↑/↓ 移动，Space 多选，Enter 将所选技能加入输入框，Esc 取消。菜单顶部常驻技能标题，右侧以低亮度 `[x]` 显示已选数量。技能显示为独立的 `@名称` 元素，可与 `@file` 文件引用一起编辑、删除和撤销。随后输入任务并发送，所有引用随同一条输入提交。

用户或 Agent 添加技能后，再次打开 `@skill` 即读取当前可用列表，发送时读取
所选技能的当前文件。直接发送自然语言任务同样会在下一次模型请求中刷新技能目录，Agent 可自行选择新安装的技能。
更新或删除技能也在下一次使用时生效。已经接受并排队的输入保留提交时的指令。

草稿保存所选技能的来源 scope、文件夹名和排列顺序。提交时，若其中一个包已停用、缺失或文档有误，界面会说明原因，整条草稿仍可修改。排队、重试和重启恢复使用受理时的正文。用 `/edit` 编辑后重新发送，会读取当前包。较早的草稿会按原文档位置或唯一名称解析。

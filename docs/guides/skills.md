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
uv run --frozen ouro config skills --home ./.ouro-dev --disable-source codex.user

uv run --frozen ouro skills list --home ./.ouro-dev
uv run --frozen ouro skills show pdf --home ./.ouro-dev
uv run --frozen ouro skills roots --home ./.ouro-dev
uv run --frozen ouro skills validate ./path/to/skill --json
uv run --frozen ouro skills install ./path/to/skill --home ./.ouro-dev
uv run --frozen ouro skills install github:owner/repo --skill skill-name --ref v1.0.0 --home ./.ouro-dev
uv run --frozen ouro skills disable skill-name --home ./.ouro-dev
uv run --frozen ouro skills update skill-name --home ./.ouro-dev
uv run --frozen ouro skills remove skill-name --home ./.ouro-dev
```

默认启用的 `dev.ouro.agent_context` 内置插件会在每次模型请求时加载开放规范的 `AGENTS.md`：依次读取
`<user-home>/.agents/AGENTS.md`、`OURO_HOME/AGENTS.md`，再从 Git 项目根目录到当前 Session workspace
逐层拼接 `AGENTS.md`。越靠后的项目规则越具体并在冲突时优先；合计上限为 32 KiB。没有 Git 根时不会向
workspace 外继续搜索。该机制只接受 `AGENTS.md`，不会把产品私有的 `CLAUDE.md`、`GEMINI.md`，或具有不同
生命周期的 `MEMORY.md`、`SYSTEM.md`、`SKILL.md` 当作别名。Agent Context 将这些规则和运行环境信息依次追加到当前请求的系统提示词。

Skills 使用标准 `SKILL.md` YAML frontmatter。用户级原生目录是 `OURO_HOME/skills`，工作区原生目录是
`<会话工作区>/.ouro/skills`。把含有 `SKILL.md` 的包放进该目录，下次打开 `@skill` 或发送请求即可使用。OURO 也可扫描 `.agents`、`.claude`、`.github`、`.copilot` 和 `.codex` 的 Skills 目录。
`--home` 优先于环境变量 `OURO_HOME`，默认目录为 `<user-home>/.ouro`。自定义 home 只切换 OURO 的
用户技能目录；Codex、Claude 等仍从系统用户主目录下的各自目录发现。默认 OURO 用户目录不会因启动目录
恰好是系统用户主目录而作为工作区来源加载。同一路径同时属于用户目录和工作区候选目录时，保留用户作用域。
需要额外共享目录时使用 `skills.paths`；完整路径规则见[Skills 发现规格](../specs/skills.md#skills-发现)。

每个包含 `SKILL.md` 的目录都是一个包。例如 `team-review` 和 `personal-review` 都可以声明 `name: review`。
使用 `ouro skills install ./collection --all` 可同时安装这两个包。只安装前者时可用
`ouro skills install ./collection --skill team-review/SKILL.md`。目标文件夹已存在时，`--force` 显式替换该文件夹。
模型可看到两份描述和各自的文档位置。`ouro skills list` 列出的位置也可传给 `show`、`update`、`remove`、`enable` 或 `disable`。

`list` 和 `prompt` 可离线查看目录来源。要查看当前 Agent 连同活动插件提供的技能，在 TUI 打开 `Manage skills`。
更新会保留你为该位置设置的启停开关。安装失败时，错误指出无法读取的文件或缺少的索引字段。`skills validate` 可以对同一来源单独运行发现。
许可证、工具说明和自定义字段可在 `skills show` 的完整原文中查看。

目录来源按 Host 与作用域使用稳定 id，例如 `ouro.user`、`ouro.workspace`、`codex.user` 和
`codex.workspace`。所有来源默认启用，可通过 `ouro config skills --disable-source <id>` 独立关闭；
TUI 的 `Actions > Skill sources` 提供相同的总开关与逐源开关，并即时刷新当前 Runtime；
自定义 `skills.paths` 条目使用自身的 `enabled` 字段。插件 Skill 属于插件贡献契约，继续通过所属插件启停，
不受目录发现源开关影响。格式错误会产生明确诊断，OURO 不会猜测或修复无效 frontmatter。

TUI 中按 `Ctrl+S` 或在 Actions 选择 `Manage skills` 浏览技能。列表按来源连续排列，右侧只显示来源，
禁用技能低亮显示且仍可进入。普通技能详情展示介绍和 `SKILL.md` 完整路径。点击同名技能时，启停操作只作用于所选的文档路径。切换或恢复会话后，列表随会话的工作区切换，用户技能和活动插件的技能继续可用。
插件技能点击后进入所属插件页，由插件统一管理。Actions 中的 `+ skill` 打开安装页，Source 可输入本地路径或
`github:owner/repo`，选择 workspace 作用域会安装到当前会话或草稿的工作区。

在 TUI 输入框首位输入 `@skill ` 选择技能：↑/↓ 移动，Space 多选，Enter 将所选技能加入输入框，Esc 取消。菜单顶部常驻技能标题，右侧以低亮度 `[x]` 显示已选数量。技能显示为独立的 `@名称` 元素，可与 `@file` 文件引用一起编辑、删除和撤销。随后输入任务并发送，所有引用随同一条输入提交。

会话中由 Agent、CLI 或其他工具安装的技能，无需重启 TUI：再次打开 `@skill` 即读取当前可用列表，发送时读取
所选技能的当前文件。直接发送自然语言任务同样会在下一次模型请求中刷新技能目录，Agent 可自行选择新安装的技能。
更新或删除技能也在下一次使用时生效。已经接受并排队的输入保留提交时的指令。

# 插件发布、Run 结算与宿主配置

2026-12-02 归档。基线为 `5223dbc3`。本轮沿插件加载、Provider 配置、Run 结束和 TUI 模型选择四条调用链收拢重复实现。公开的 SDK、worker 协议及会话存储格式沿用基线契约。[代码组织](../../architecture/code-organization.md) · [插件契约](../../specs/plugins.md) · [会话持久化](../../specs/session-persistence.md)

## 职责与变化来源

| 入口 | 共用的实现 | 各自负责的决策 |
|---|---|---|
| 插件加载与发布 | 宿主清单登记每类贡献的准备、投影和协议适配。目录所有权与可选项诊断共用贡献标识。具有单参数回调的注册项共用代次调用保护。 | Manifest 权限由各类准备规则检查，worker 解码器校验消息形状和工具 schema，MCP 资源加载器保留具体连接诊断。策略注册表只共享超时与脱敏信息，各策略决定拒绝或继续。[贡献清单](../../../ouro/plugins/contributions/inventory.py) · [协议解码](../../../ouro/plugins/worker/codec.py) |
| Provider 创建、替换和编辑 | CLI 与应用共用连接选项，创建和替换通过同一条配置写入路径。局部更新在配置锁内读取当前重试策略、合并指定字段并写回。 | 应用选择内置模板或自定义配置。模板更新保留三方合并规则，显式替换保留 Provider ID。端点能力参数统一由 CLI 解析器声明。[配置用例](../../../ouro/application/configuration/facade.py) · [配置写入](../../../ouro/config/providers/manager.py) |
| Run 完成、失败和暂停 | 在一次会话事务内读取最新状态并提交 Run、消息和事件，提交成功后发布事件。两个原生后端共用请求结算及运行时快照查询。 | 完成时保留最终消息，失败时标注未完成的输出，暂停时保留原因和下一模型轮次。文件后端与 SQLite 各自负责加锁、事务与恢复。[Run 生命周期](../../../ouro/application/runs/lifecycle.py) · [会话记录](../../../ouro/sessions/backends/records.py) |
| 子 Agent 与上下文压缩的模型设置 | 菜单按路由建一次索引，共用显式路由、默认模型和已失效选项的显示规则。 | 两个设置页各自决定会话模型的文案、分组和保存规则。索引只存在于该设置页的生命周期。[模型菜单](../../../ouro/tui/features/providers/model_menus.py) |

## 生产代码规模

对基线和交付版本的 `ouro/`、`ouro_upgrade/`、`packages/tui-themes/src/` 统计全部 Python 文件的物理行，含空行和注释。测试、文档和开发工具另计。

| 指标 | 基线 | 交付版本 |
|---|---:|---:|
| 生产 Python 文件 | 670 | 668 |
| 生产 Python 行数 | 143,412 | 142,142 |
| 31 个变更生产文件的行数 | 16,112 | 14,842 |

全项目净减 1,270 行（0.89%）。其中插件与策略减少 638 行，Provider 配置与 CLI 减少 434 行，Run 与会话减少 195 行，TUI 减少 3 行。实际减幅低于 15% 的预期。协议适配、各策略的失败决定以及不同后端的崩溃恢复都有独立的行为契约，本轮保留了这些边界。

## 行为与工程验证

- 用内置 Faux 通过实际 CLI 在 Files 与 SQLite 上分别新建并续跑同一会话。每个后端只列出一个会话，两次 Run 均完成，历史按顺序保留四条消息。Provider 从模板创建、局部更新、替换为自定义连接后仍使用同一 ID。
- 通过文件锁安排两个独立的局部重试配置写入，断言重新打开配置后保留两项修改。同一用例在基线复现了退避倍率被旧值覆盖的问题。[并发配置回归](../../../tests/application/test_configuration.py)
- 在临时 home 安装真正的 stdio 示例 worker，让其返回数组形式的工具 schema。启用结果为 `failed`，诊断为 `worker tool parameters_schema must be an object`。错误在协议入口报告。
- Run 的故障注入覆盖提交失败、取消先于完成和响应已提交的情形。断言从公开生命周期入口检查两种后端内实际持久化的状态。[Run 终态回归](../../../tests/application/test_run_terminal_commits.py)
- Ubuntu（WSL2）、CPython 3.14.8 在 Linux 临时文件系统上通过 33 项定向测试，覆盖文件锁下的 Provider 并发更新及 Files、SQLite 的 Run 终态提交。
- Windows 的完整测试运行通过 8,528 项、跳过 9 项，覆盖率为 89.51%。基础依赖隔离环境另通过 429 项测试。
- Ruff 检查、格式检查、mypy 与字节码编译均通过。核心包和主题包均构建了 sdist 与 wheel，基础安装和带主题安装分别通过安装后检查。[贡献指南](../../../CONTRIBUTING.md)

## 同机性能对照

在 Windows、CPython 3.14.6 和同一套锁定依赖下，分别加载 `5223dbc3` 和交付版本，使用独立的临时 home。下表为耗时中位数。Provider 的 25 对样本交替执行并轮换先后顺序，其余路径按版本分组采样。

| 测量入口与负载 | 每版本样本 | 基线（ms） | 交付版本（ms） |
|---|---:|---:|---:|
| Provider 从模板创建、局部更新、替换为自定义连接 | 25 | 67.563 | 67.445 |
| Files 完成 Run，已有 1,024 条消息、8 个旧 Run | 11 | 87.005 | 52.754 |
| SQLite 完成 Run，同上 | 11 | 50.757 | 21.965 |
| Files 结算请求头，已持久化 256 KiB 输入 | 11 | 9.379 | 6.727 |
| SQLite 结算请求头，同上 | 11 | 6.265 | 5.905 |
| 进程内命令插件启用并禁用 | 7 | 42.302 | 27.287 |
| stdio 工具插件启用并禁用 | 7 | 190.216 | 117.848 |
| 构造子 Agent 模型设置页，1,000 条路由 | 11 | 29.289 | 0.441 |
| 构造压缩模型设置页，同上 | 11 | 29.806 | 0.425 |

两个版本使用同一份公开 Run 完成入口基准。插件完成启停后，代次、worker 和动态模块的残留数均为 0。[Run 完成](../../../dev/benchmarks/run_completion.py) · [请求头结算](../../../dev/benchmarks/context_completion.py) · [插件启停](../../../dev/benchmarks/plugin_lifecycle.py)

上一轮在持续负载下测得的终端尾延迟仍由路线图跟踪，本轮的设置页测量覆盖模型目录构造。[TUI 响应性验收](../roadmap.md#tui-产品化增强)

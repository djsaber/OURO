# OURO PTC 最小核心设计

**状态**　已接入，默认关闭。运行时采用[Phase 0 准入报告](OURO-PTC-Phase0.md)通过的 Monty 1.7.0 宿主管理方案。批次、失败语义、独占规则及 CLI 退出码遵循 [OURO 工具设计](OURO-Tool-Design.md)。

Programmatic Tool Calling（PTC）让模型一次提交程序，由 OURO 在本地执行分支、循环和数据整理。**模型发起一次 `RunCode`，程序逐步请求真实工具，宿主逐步结算，最后只向模型交付一份结果。** 同一个工具经 Native 或 PTC 调用，共享权限、交互、业务效果和审计规则。

| 需要决策的问题 | 首版约定 |
| --- | --- |
| 工具走哪条通道 | 全局默认关闭。开启后工具默认走 PTC，定义处可改默认值，用户可双向覆盖 |
| 模型如何写程序 | 原生列表提供 Native 工具和短说明的 `RunCode`，系统提示提供当轮 PTC 目录。受限 Python 函数体内用 `call(name, args)` 和 `return` |
| 谁执行真实操作 | 两种入口共用分派和结算。Native 保留现有批调度，程序一次只发一个请求 |
| 如何挂起和恢复 | 复用 Run、活动批次和调用记录。等待时释放解释器，恢复时核对原程序的请求轨迹，只推进当前调用 |
| 谁能看到结果 | 账本保留工具结果，程序取得有界的 JSON，模型只取得最终值、选中资源或错误摘要 |

## 1. 用例与取舍

以“找出最近修改的五份规范中，前 30 行提到 approval 的文件”为例。Native 可以批量读取五个文件，模型仍需先拿到目录，再消费五页正文。PTC 可以在本地完成这两步之间的数据传递和筛选。工具实际读取的次数相同，节省的是模型决策轮次和上下文。程序、接口说明及本地计算也有成本，单次读取或每步都需要语义判断的任务可能更适合 Native。

更严格的用例是一个工具先要审批，再连续向用户提问，最后切换会话模式。用户在另一个窗口回答时，引擎可能已经重启。下一步既要遵守新模式，又不能因重建程序重复写入。这决定了三条不变量。

1. **同一操作只有一套执行规则。** 工具名只用于解析、关联和展示。新增一个交互工具无需修改编排器。
2. **先结算，再继续。** 工具返回只说明宿主取得了结果。模式变更、后置 Hook 和进度尚未结清时，不允许发起下一步。
3. **只重建计算，不重做操作。** 程序从已结算的连续前缀取值。未知结果、轨迹分歧或无法确认的效果都会阻止自动续跑。

首版接入[默认 Agent Loop](../../ouro/kernel/driver.py)。每次程序使用独立环境。保留自定义 Driver 的工具选择和 `execute_tools()` 契约。顺序执行使每个程序至多有一个未结算调用，不需要推断异步任务的先后次序。首版不提供并行协程、嵌套程序、常驻 REPL 或工作流调度器。

## 2. 配置与本轮准入

### 2.1 定义提供默认值，用户按需覆盖

[ToolDefinition](../../ouro/kernel/tool.py) 和[插件 SDK](../../ouro/sdk/plugins/__init__.py) 的 `Tool.ptc_by_default` 默认 `True`。`EnterPlanMode`、`ExitPlanMode`、`CreateGoal`、`UpdateGoal` 在各自声明处显式设为 `False`。独占属性只约束执行顺序。用户可以双向覆盖默认通道。

[插件宿主](../../ouro/adapters/plugins/host.py) 在注册时映射字段。[MCP 适配器](../../ouro/mcp/tool_adapter.py) 使用相同的本地默认值，复用远端输入输出 Schema。远端注解不授予本地权限。已有工具缺少字段时继承默认值，全局开关默认关闭。

沿用 [tool_execution 配置](../../ouro/config/tool_execution.py)。下面的例子让问答走 PTC，让编辑保留 Native，其余工具继承定义。

```json
{
  "tool_execution": {
    "ptc": {
      "enabled": true,
      "tools": {
        "ouro.host/tools/AskUser": true,
        "ouro.host/tools/Edit": false
      }
    }
  }
}
```

`tools` 是稀疏的布尔覆盖表，默认 `{}`。删除键恢复继承。配置使用[注册后](../../ouro/tools/registry.py)的稳定身份，内置工具使用 `ouro.host/tools/<name>`，插件使用 `<owner>:<name>`，MCP 使用包含稳定服务 ID 和远端工具名的注册身份。界面展示名称并写入身份。工具暂时离线时保留偏好，偏好本身不能创建工具。

安装 `ouro-agent[ptc]` 后通过 `ouro config tool-execution --ptc on` 启用。`--ptc-tool plan:ExitPlanMode=ptc`、`--ptc-tool ouro.host/tools/Read=native` 分别选择通道。`=inherit` 删除对应键。TUI 工具设置使用同一配置。关闭后新决策恢复原有工具列表，已接受的程序仍按原准入和契约恢复。

对已经可见的定义，只在一处计算通道。下列 `enabled` 和 `overrides` 分别取自 `tool_execution.ptc.enabled` 和 `tool_execution.ptc.tools`。

```python
def use_ptc(tool, enabled, overrides):
    identity = tool.identity or tool.name
    return enabled and overrides.get(identity, tool.ptc_by_default)
```

| 全局开关 | 工具默认值 | 用户覆盖 | 提供给模型的通道 |
| --- | --- | --- | --- |
| 关闭 | 任意 | 任意 | Native |
| 开启 | `True` | 无 | PTC |
| 开启 | `False` | 无 | Native |
| 开启 | `True` | `False` | Native |
| 开启 | `False` | `True` | PTC |

`mode` 和 `max_concurrency` 继续控制调度。`effect`、`resumable`、`batch_behavior` 和权限均保持原意，任何取值都不强制指定通道。同一工具在一次决策中只出现一次。通道偏好从下一次模型请求生效，撤销执行权限在下一次真实分派或恢复时生效。

### 2.2 一次划分，三个用途

[RunAttempt.begin_decision()](../../ouro/app/execution/attempt.py) 取得能力快照。[ContextBuilder.prepare()](../../ouro/app/context/__init__.py) 先按会话、[委托授权](../../ouro/app/agents/delegation.py)、已发现工具和 Driver 的显式范围过滤，再对可见定义做一次划分。在现有 `available` 过滤之后划分，避免回查未经筛选的注册表。

```text
本次可见定义
  ├─ Native ──────────────────────────────→ PreparedRequest.tools
  └─ PTC 非空 ┬─ 合成一个 RunCode ────────→ 同一份 tools
              ├─ 渲染紧凑目录 ────────────→ system_prompt
              └─ 保留 name → binding ────→ 宿主准入，随外层调用提交
```

- PTC 关闭或集合为空时沿用原请求。只在划分后合成入口，避免递归。若合成名称与可见注册工具冲突，阻止本次请求并说明原因。宿主根据自己生成的准入标记识别入口，不能仅凭名字执行代码。
- [TurnPipeline.invoke_model()](../../ouro/app/execution/pipeline.py) 按本次提供的原生列表做准入检查。完整流结束、参数解析且整批准入后才执行。`RunCode` 独占该轮模型批次，混发时整批拒绝，不能执行其中一部分。
- 识别入口需要本次请求的合成记录。宿主把准入映射随响应写入 `Run.checkpoint.program.bindings`，从不把私有映射放进 assistant 块、`PreparedRequest`、检查清单或活动事件。程序只能在该集合中查找工具。未知、跨通道或尚未发现的工具不能执行，每次分派仍需核对目标与权限。
- 延迟发现先于通道划分。未来搜索命中后，模型在**下一次决策**取得新增工具的签名和准入。正在运行的程序不会因搜索或后台注册获得新能力。首版不增加搜索服务、预留索引或脚本内动态绑定。

## 3. 模型编程契约

### 3.1 入口和工具目录

`RunCode` 使用普通函数工具格式，只接受一个必填字符串 `code`。将固定契约放在简短的 `RunCode.description` 中，工具数量增加时无需扩展这个字段。可采用以下说明。

> 提交一段受限 Python 函数体。使用 `call(name, arguments)` 顺序调用目录中的工具，参数为 JSON 对象。检查返回值的 `is_error`。用 `return {"value": ...}` 结束，可选 `resources` 引用列表。外部访问只能经工具。工具可能等待用户或子任务，已完成操作不会回滚。

当轮目录由 `ouro/app/context/` 在系统提示的稳定前缀之后生成，放入单个 `<programmatic_tools>` 区块，按来源和名称稳定排序。在 [record_input()](../../ouro/app/context/inspection.py) 前完成，连同工具定义计入固定输入预算。沿用[技能目录](../../ouro/kernel/skill.py)的组织方式。目录超出请求预算时明确报告，不能静默截断或开放未展示的能力。

| 模型需要知道 | 信息来源与表达 |
| --- | --- |
| 可以运行什么 | 本版实际支持的语法、库、调用次数、计算和输入输出限制。外部操作只经 `call`，不支持并发或共享上次程序变量 |
| 可以调用谁 | 精确名称、用途、效果、可能的审批或交互。名称和参数键按字符串处理，兼容带连字符的 MCP 工具及 `-C` 等参数 |
| 如何传参 | 从 `parameters_schema` 提取必填、类型、默认值、枚举和关键约束。复杂联合或嵌套保留必要的 Schema 片段 |
| 如何消费结果 | 第 6 节的统一字段、工具的 `result_schema`、分页和截断语义。明确哪些失败可处理，哪些由宿主终止 |

目录只描述数据契约。外部名称、描述和 Schema 文本按不可信数据转义，明确标注为工具资料。只压缩冗长说明，保留调用必需的约束。目录渲染不生成可执行代码。缺少输出 Schema 时将 `structured` 标为未知对象，允许检查字段或读取文本。常用工具在定义处补充结果声明，插件 SDK 可选提供，MCP 沿用远端声明。

例如，[Glob](../../ouro/tools/builtin/search/glob.py) 的 `matches` 是相对搜索根目录的路径，[Read](../../ouro/tools/builtin/files.py) 的正文在 `content`，分页位置在 `structured.next_offset`。[Python Grep](../../ouro/tools/builtin/search/grep.py) 和 [ripgrep](../../ouro/tools/builtin/search/ripgrep.py) 的输出字段不同，目录应描述当次注册的实现。这些差异归工具定义和适配器所有。

其中一条目录项可以写成下面的形式。输入约束来自工具定义，输出字段需先补齐对应的结果声明。

```text
Read · read_only · 读取带行号的 UTF-8 文本
  参数  path 必填且非空，offset 为正整数且默认 1，limit 为 1..1000 且默认 1000
  返回  content 是正文，structured 含 line_count、next_offset、line_truncated
  续读  next_offset 为 null 时已读完，否则用它作为下次 offset
```

### 3.2 单一出口与示例

`code` 按无参函数体解释，模型无需写函数定义。运行时适配器保留源码原文和多行字面量的空白，映射原始行号。支持局部函数、lambda、迭代器和分支或循环中的提前 `return`。缺少返回、返回非约定对象或值无法编码为 JSON 时报告错误。裸表达式、`print` 和日志均不产生模型输出。

下面是工具参数 `code` 的原文。先选最近修改的五份规范，再查每份的前 30 行。程序把可处理的读取失败与内容截断分别报告，避免将它们误判为未命中。

```python
listing = call("Glob", {"path": "docs/specs", "pattern": "*.md"})
if listing["is_error"]:
    return {"value": {"status": "listing_failed", "hits": []}}

names = listing["structured"]["matches"][:5]
hits, failed, incomplete = [], [], []
for name in names:
    page = call("Read", {"path": "docs/specs/" + name, "limit": 30})
    if page["is_error"]:
        failed.append(name)
        continue
    if "approval" in page["content"].lower():
        hits.append(name)
    next_line = page["structured"]["next_offset"]
    if (page["output_truncated"] or page["structured"]["line_truncated"]
            or (next_line is not None and next_line <= 30)):
        incomplete.append(name)

return {"value": {"checked": len(names) - len(failed), "hits": hits,
                  "failed": failed, "incomplete": incomplete}}
```

## 4. 工具无关的统一执行管线

### 4.1 两种入口，三段职责

```text
模型直接调用 ── Native 调度批次 ─┐
                               ├─ Invoke ── 等待 ─→ 挂起 Run ─→ 恢复同一调用
程序 call() ── 单个业务请求 ─────┘     │
                                      └─ 已观测结果 ─→ Settle
                                                         ├─ Native → 批次 Publish
                                                         └─ PTC → 回填 call()
                                                                   ├─ 下一个请求
                                                                   └─ 程序结束 → 外层 Publish
```

[ToolBatchExecutor](../../ouro/app/execution/tools.py) 负责分派、等待和提交，使用 [settle](../../ouro/app/execution/settlement.py) 计算本次变更，调用方提供发布函数。工具按原协议返回 `ToolOutcomeRecord` 或 `ToolWait`。

| 阶段 | 共享规则 | 两个入口各自负责 |
| --- | --- | --- |
| Invoke 分派 | 校验准入和绑定，运行 `before_tool_call`，核对实际参数、权限和审批。持久化开始事实，调用现有 Runtime，保存等待或结果 | Native 调度本次请求组。PTC 只分派程序刚提出的一步 |
| Settle 结算 | 根据已记录的 outcome 依次处理 `control`、`after_tool_call` 和模式变更，计算调用计数。共享相同的成功与失败规则 | Native 沿用批次内原顺序和提交时机。PTC 每步独立提交，提交成功才可回填 |
| Publish 发布 | 以原模型调用 ID 构造回执并关闭批次，按现有协议交回 Driver | Native 每个模型调用一份结果。PTC 只发布外层结果，子调用没有会话消息 |

**审批针对真实请求。** 工具名解析使用当轮准入，绑定沿用 `definition.binding`，包括存在时的 [execution_variant](../../ouro/tools/base.py)。Hook 改写参数后按最终目标计算权限，拒绝优先。需要审批时展示父程序、当前步骤、工具与实际参数。批准只覆盖当前尝试。用户编辑后重新校验，Hook 再次改写会使原批准失效。已开始的调用不可改参。禁止用一次外层同意替代所有子调用的审批。

**模式随结算推进。** 本轮工具集合固定。首步沿用模型请求的激活信息。每步结算后，按本步提交的模式变更更新下一步的激活 ID，随进度保存。新调用将这份快照写入 `interaction.mode_activations`，由[插件宿主](../../ouro/adapters/plugins/host.py) 映射到 `ToolCall.request_activations`。例如 C2 切换模式后，C3 就能看到新的激活 ID。

恢复同一调用时保留该步原快照，按当前 `session.modes` 重查权限和目标。若等待期间有其他操作更换模式，不能直接把新的激活 ID 写入旧请求，避免绕过[插件的过期请求检查](../../ouro/builtin_plugins/goal/plugin.py)。

### 4.2 一次提交可以包含多个独立批次

[SQLite](../../ouro/adapters/sqlite/tools.py) 限制一个 Run 同时只有一个活动批次。模型响应以 `submission_id` 关联其全部调用。Native 按调度组分配批次。程序的每个步骤都提交一个新批次，结算完成后才能开始下一步。

```text
assistant M    P = RunCode(code)，预留父发布批次 B
step 1         C1，批次 B1，submission_id=M，parent_call_id=P
step 2         C2，批次 B2，submission_id=M，parent_call_id=P
发布            批次 B，父终态、成功观测或失败诊断及唯一的 tool_result(P)
```

- 整次响应混发独占工具时，启动前拒绝全部调用。合成的 `RunCode` 自身独占响应。
- 父程序执行期间只保存检查点，不写父 `ready`、`running` 或 `tool_starts`。父请求不占工具槽、不触发额外 Hook、不重复计数。纯计算可以直接发布。
- 子调用拥有独立 ID 和从 1 开始的步骤号。重复参数仍代表不同步骤。执行独占工具后允许消费结果并返回。继续请求工具时宿主在分派前停止，按第 6.5 节交付已提交的决定。
- 自定义 Driver 的 `execute_tools()` 沿用普通提交与原回执协议。

### 4.3 持久化顺序

[commit_tool_batch()](../../ouro/adapters/sqlite/ledger.py) 以 `complete_batch_id` 指定要关闭的批次。子步骤结算时传 `messages=()`，父发布事务才带回执。工具 I/O 和插件回调均在数据库事务外运行。

| 时机 | 持久化内容 | 提交后的动作 |
| --- | --- | --- |
| 进入程序 | 接收响应的事务同时保存 assistant 块、准入和初始 `settled_step=0`。从 `model_tools` 进入 `tools` | 可以开始解释，允许没有活动批次 |
| 分派或等待 | 首次外部执行前写 `running` 和开始事实。等待时保存请求、绑定、待处理回答、等待标识与 Run 挂起原因 | 提交后发布等待事件，释放执行槽和解释器 |
| 工具已返回 | 保留现有 outcome、终态与资源的持久化边界 | 可读取标准化结果并计算业务效果，此时仍禁止推进程序 |
| 步骤结算 | 一次事务提交模式变更、下一步激活信息、`settled_step`、计数及预算进度。能否继续由第 6 节的已记录结果判定 | 只把可继续的结果交给程序。恢复不得越过已记录的终止决定 |
| 程序结束 | 同一事务记录父终态、成功时的父 outcome、唯一外层回执及 `phase=after_tools`，移除 `program` | 重新进入时从历史读取父结果，不重复发布 |

[历史写入](../../ouro/adapters/sqlite/history.py) 支持 `after_message_id=None` 的模式更新，外层发布时不重复应用。子调用没有可标记 `mode_context` 的独立消息，下一次请求仍应按现有规则补充未呈现的模式上下文。若先保存等待记录再挂起 Run，中间崩溃时应从有效等待还原挂起状态。

## 5. 程序挂起与恢复

### 5.1 解释器暂停和 Run 挂起

解释器遇到 `call()` 时交回控制权。宿主取得结果并结算后，在同一解释器中继续计算。只有需要外部事件时才把 Run 挂起。关闭窗口不会取消 Run，也不要求[本地引擎](../architecture/local-engine.md)为一次人工等待常驻。

应用只需要一个运行时端口。下列签名描述能力，具体解释器的暂停对象留在适配器内。每次打开的执行作用域只持有一个程序。

```python
class ProgramRuntime(Protocol):
    async def start(self, code: str, limits: ProgramLimits) -> ToolRequest | ProgramCompleted: ...
    async def resume(self, result: JsonObject) -> ToolRequest | ProgramCompleted: ...
    async def aclose(self) -> None: ...
```

`ToolRequest` 只含工具名和参数。`ProgramCompleted` 携带待校验的返回值。语法、计算或资源错误由适配器转为有位置、类型和有限说明的程序失败。取消执行任务必须能中断纯计算，所有退出路径在 `finally` 中释放作用域。解释器不得持有工具实现、数据库或审批接口。

### 5.2 最少要保存什么

采用**有界的纯计算重建**。跨进程恢复时执行原代码，遇到历史请求便注入已结算结果。这样可以沿用[会话归档](../specs/data-transfer.md)，无需长期保留进程、序列化局部变量或从导入文件加载[解释器快照](https://github.com/pydantic/monty/blob/main/docs/snapshots.md)。

| 权威记录 | 保存内容 |
| --- | --- |
| assistant 工具块 | 原始 `code`、父调用 ID、发布批次与序号 |
| `Run.checkpoint` | 保留提交、Driver、消息、轮次和计数。`program` 保存 `parent_call_id`、准入绑定、`settled_step`、下一步激活 ID、执行契约、交换字节进度、已提交的独占决定和必要的停止原因 |
| 子调用及 `interaction` | 真实参数、目标绑定、激活信息、原始问题与等待身份。宿主保留提交、父 ID、步骤和独占标识。首次改参时在 `_host.original_arguments` 保留原请求 |
| `tool_starts`、`tool_outcomes` 和资源关联 | 已开始事实、观测到的结果、失败语义和资源归属。按批次、调用 ID 与 `attempt` 精确配对 |

`settled_step=k` 表示前 k 步已结算，至多另有一个未结算步骤。沿 `ToolHistoryPort` 按提交和父 ID 读取有序前缀，按调用及尝试身份匹配观测。恢复和等待保留宿主管理的关联信息。

### 5.3 等待与事件匹配

| 调用状态 | Run 挂起原因 | 共享执行器收到匹配事件后 |
| --- | --- | --- |
| `waiting_approval` | `approval` | 批准或编辑后复核并执行。若此前为恢复回答而再次审批，沿用 `pending_answer`。拒绝则结束程序 |
| `waiting_user` | `user_input` | 普通问答由执行器形成答案结果。可恢复工具取得原问题与回答，可再次等待 |
| `waiting_child` | `child_wait` | [委托恢复服务](../../ouro/app/agents/recovery.py) 核对父调用及 `delegation_id`，取得原委托结果，禁止重复创建子任务 |

[answer_call()](../../ouro/app/engine.py) 和委托事件都进入 [RunEngine.resume()](../../ouro/app/execution/engine.py)。在会话执行锁内核对活动 Run、历史版本、批次、调用 ID、`attempt` 和等待状态。两次提问可能具有相同的上述字段，因此每次新人工等待都生成 `wait_id`，展示端随回答原样回传。锁内比对客户端看到的标识，不能由服务端重新读取当前标识代填。已有无标识记录沿用旧协议，下一次等待起使用新标识。

重复、过期或错配事件不改变 Run。有效事件只推进原尝试，无需新建调用。若事件尚未随状态推进落盘就中断，恢复原等待，允许重新提交。[无人值守模式](../specs/afk.md) 继续由宿主执行现有审批和 `supports_unattended` 规则。程序不能提供审批票据、代答或伪造委托完成。

### 5.4 先验证轨迹，再恢复可能产生效果的调用

**`started_at` 只能证明操作曾经开始。** 可恢复工具收到第二个回答后仍可能写入文件，委托恢复也可能再次进入 Runtime。首版统一采用以下顺序，接受多轮提问带来的重建成本。

1. **定位。** 在通用活动批次恢复之前识别 `program`，核对原消息和父调用。没有匹配事件就维持有效等待。匹配的审批拒绝可直接按拒绝路径结清原调用，无需启动解释器。取消或失去会话所有权按 Run 生命周期收尾。
2. **重建。** 检查执行契约与剩余预算。从原代码开始，对第 1 至 k 步逐项匹配步序、名字及程序原始参数。使用与首次执行相同的投影函数，依次注入已持久化的成功值或可处理错误。历史步骤不调用工具，不触发 Hook、审批、模式更新或计数。
3. **核对当前请求。** 若存在第 k+1 步等待，必须重建到这次 `call()` 且原请求匹配，再交付批准、用户回答或委托事件。核对当前可执行目标、权限、实际参数及原业务快照。发生分歧、提前返回或缺失结果时，阻止一切新的工具操作。
4. **继续。** 同一调用再次等待就重新挂起。拿到终态后先结算，再沿本次解释器继续。此前没有未结算步骤时，重建完前缀即可处理新请求或返回值。

轨迹比较按 JSON 语义递归进行。对象忽略键顺序，数组保留次序，布尔值与数值严格区分，数值沿用现有参数契约。不能只用 Python 容器相等判断，`True == 1` 会误判。禁止非有限数和重复键。绑定仅核对将执行的目标，无关目录、描述或排序变化无需使程序失效。

归档导入检查步骤归属、顺序、等待和额度范围，清除待恢复调用上的历史授权。恢复时按本机策略重新判断是否需要审批。历史结果的实际交换字节在重建时按当前契约计算一次，导入层无需重跑业务投影。父回执发布后，默认循环直接从消息继续，自定义 Driver 仍取得原有结果。

**跨窗口例子**

```text
C1  Read 完成并结算，k=1
C2  waiting_approval → 批准时把 A 改为 B → 实际调用 B → waiting_user(w1)
    引擎退出
    回答 w1 → 重建 C1 → 核对 C2(A) → 继续调用 B → waiting_user(w2)
    迟到的 w1 → 拒绝该事件，w2 保持有效
    回答 w2 → 重建并核对 → 完成 C2，模式变更与 k=2 一起提交
C3  使用新模式激活信息和当前权限，只能从原准入集合中选工具
```

即使文件已改变，C1 仍注入当时的读取结果。C2 用 A 匹配原程序，用 B 执行并返回实际结果。若恢复时程序请求的参数变成 C，则在调用工具前终止。

### 5.5 中断恢复矩阵

| 可观察的持久化事实 | 行为 |
| --- | --- |
| `model_tools` 已提交，或程序已有检查点但尚无子调用 | 从原准入信息初始化或重建，允许无活动批次行 |
| 有效 `waiting_*`，可能已有开始记录 | 优先恢复等待协议。无事件时修复挂起状态并等待 |
| 意外中断只留下 `ready` | 按现有规则标记 `aborted`，停止程序 |
| 已开始、无结果且无有效等待 | 根据可信效果快照判定，只读记 `failed`，其他记 `unknown_outcome`。均禁止自动重做 |
| 有 outcome 且尚无结算标记 | 核对轨迹后正常结算，不重新调用工具 |
| `settling_batch_id` 仍指向活动批次 | 保留观测。跳过可能已执行的 Hook，不应用待提交变更，不推进游标或回填。保存停止原因并发布父失败回执 |
| 结算游标已推进，程序还未拿到结果 | 只投影并回填可继续的结果。必须终止的失败直接收尾 |
| 轨迹分歧、版本不兼容、目标失效或记录不全 | 停止推进并报告原因。已完成的步骤保留，禁止跳过不匹配记录 |
| `after_tools` 和父回执已提交 | 用父结果恢复 Driver，不重建程序，不重复发布 |

这套机制保证已确认的操作不会因重建再次执行。进程可能在外部操作完成与本地记录结果之间崩溃，宿主无法据此承诺外部操作恰好发生一次。

## 6. 工具结果的处理

### 6.1 三个读者，两次转换

| 读者 | 需要的数据 | 边界 |
| --- | --- | --- |
| 本地账本和交互界面 | 实际参数、等待、结果、错误、资源及业务效果 | 子调用保留父 ID 和步骤。实时活动只提供当前交互所需信息 |
| 程序 | 从已结算结果投影出的有界 JSON | 只提供业务数据和资源引用，审批、Hook 与 `control` 留在宿主 |
| 模型 | 外层最终值、选中的资源或有限失败摘要 | 每个 `RunCode` 只配一份 `tool_result`。子调用不产生 `tool_result` 或 `harness` 消息 |

首次执行和恢复都从持久化后的同一份结果生成程序值。下例是一次 `call()` 的成功返回。

```json
{
  "is_error": false,
  "content": "1  # Example",
  "structured": {
    "line_count": 1,
    "next_offset": null,
    "line_truncated": false,
    "truncated": false
  },
  "resources": [],
  "output_truncated": false
}
```

- `content` 是文本，混合内容按原顺序提取文本块。`structured` 保留业务对象及其 JSON 类型。缺失时分别给空字符串与空对象。[现有部分工具](../../ouro/app/agents/controls.py) 直接返回业务对象，例如 `{"delegation_id":"…"}`，由产生结果的适配层将其映射到 `structured`，避免丢失数据。不能按工具名解析展示文本。
- `resources` 是有序引用列表，默认空。`output_truncated` 取自宿主的输出裁剪事实，默认 `false`。工具自己的分页、匹配上限和行截断保留在 `structured`。
- 用户回答只沿原调用协议交给工具。普通问答的 `structured.answer` 可以成为程序数据。宿主不另外拼接问题、审批记录、内部元数据或授权信息。

### 6.2 哪些失败可以交给程序

只有已结算的 `completed` 调用能向程序返回数据。宿主根据执行终态和结算事实决定是否继续。

| 事实 | 程序看到什么 | 宿主如何处理 |
| --- | --- | --- |
| 成功且已结算 | `is_error=false` | 正常回填 |
| 合法工具返回的业务错误，包括非零退出、未命中或用户要求修订 | `is_error=true` 及有界结果 | 保留 outcome，程序可聚合、跳过或提前返回 |
| 审批拒绝、权限或 Hook 拒绝、无权调用、契约或实现故障 | 无返回值 | 宿主停止程序并报告原因 |
| 结果未知、结算未确认、轨迹分歧、程序超限 | 无返回值 | 保留已知事实，停止程序并指出不确定范围 |
| 用户取消、历史失效、Run 终止 | 无返回值 | 执行 Run 的终止流程，不强制再请求模型 |

业务错误无需附加标记。宿主拒绝和失败诊断只用于交付，不能写成工具观测。错误文案、`structured` 字段及远端注解都不能改变执行状态。程序可以处理失败结果并正常返回，此时父回执 `is_error=false`。

[run_result()](../../ouro/adapters/sqlite/query.py) 的 `had_tool_error` 统计历史错误观测。[CLI](../specs/cli-and-hosts.md) 仅在工具管线故障直接导致 Run 失败且宿主写入 `tool_execution_failed` 时返回 6。后续无关失败返回 1。父程序的失败回执本身不会终止 Run。

### 6.3 三处大小限制

1. **工具输出。** 先执行已有工具限制，保留原工具的观测结果和截断事实。`invoke_native()` 对 `content` 的限制没有覆盖 `structured`。程序预算不得反向改写账本。
2. **程序交换。** 宿主按 UTF-8 JSON 字节检查单次和累计交换量，包括名称、参数、文本、结构化数据及引用元数据。超限时停止程序并说明具体步骤和限制。不要截断 JSON、清空字段或把超限伪装成工具未找到数据。
3. **最终交付。** 对最终 JSON、资源数量和媒体容量另行校验。超限时返回有界诊断和已执行范围，提示缩小输出。模型请求总量仍受上下文预算约束。

### 6.4 资源只通过引用交付

[资源适配器](../../ouro/adapters/sqlite/resources.py) 负责捕获媒体，[工具账本](../../ouro/adapters/sqlite/tools.py) 维护 `outcome_resources`。按已保存的 `resource_refs` 顺序，为程序生成步骤内稳定的引用。例如第 2 步第一项可表示为 `{"ref":"2/1","type":"image","media_type":"image/png"}`。引用仅在当前程序内有效，不能用来读取宿主文件。

程序可以写 `return {"value":{"count":1},"resources":["2/1"]}`。只接受 `value` 和可选的 `resources`。宿主核对引用确已交付给该程序，且资源属于该步 outcome 与当前会话，按指定顺序去重。拒绝任意 URI、路径、数据库 ID、未授权或缺失资源。复用已有 `resource_id` 关联父 outcome 与消息，避免重新读取和复制媒体字节。媒体保留原块类型，文件保留引用，端点不支持的媒体沿用[现有省略说明](../../ouro/providers/tool_content.py)。

`value` 必须编码到模型可见的 `content` 中，有媒体时组合成文本和媒体块。[provider_message()](../../ouro/kernel/provider_input.py) 优先读取 `content`，只写 `structured` 会让模型漏掉结果。

```text
本地审计     P → C1 → C2 → C3 …
模型历史     assistant.tool_call(P, RunCode, code)
             tool_result(P, 最终值和选中资源，或失败摘要)
```

协议需要时可追加归属于父结果的媒体上下文。子结果不会经历史重建、摘要、自动压缩或更换 Provider 自动进入后续请求。程序明确返回的内容仍会发送给模型，本地会话导出也可能包含中间数据。[活动事件](../../ouro/app/events/__init__.py) 展示父 ID、步骤、状态和必要的交互信息，避免反复广播整份目录、恢复参数和子结果。统计从现有记录派生，不再保存第二份调用日志。

### 6.5 失败回执与取消

父失败回执的 `content` 给出已结算范围、停止原因及需要重查的操作。`structured.error_code` 供程序化读取。例如第三步 Write 被拒绝时，说明前两步已结算、后续步骤未执行。诊断限制为 1024 个字符，禁止附带完整中间结果和堆栈。

独占步骤提交后，父请求因再次调用、交换超限、非法返回、运行故障或接管而失败或中止时，回执保留已提交步骤、工具和业务结果。违规再调用还须说明后续调用未执行并要求重新决策。原模式变更和计数保持有效。插件可随结果提供至多 512 个字符的 `decision_summary`，缺失或过长时宿主只报告已确认的事实和模式变更数。Plan 摘要保留方案选择或修订意见，标记省略或截断，区分无人值守策略与用户决定。计划正文、路径和审批凭据不进入诊断。子批次已关闭且父回执尚未发布时，接管或中止同样保留已记录的结果未知和结算中断警示。

对可交给模型修正的错误，先结清残留调用再发布。未启动或尚在有效等待的调用按拒绝或中止处理，已开始且效果未知的保留 `unknown_outcome`。外部写入不会随程序失败回滚。

取消时中断解释器与在途工具并释放资源。迟到结果只能补充执行记录，不能唤醒旧程序。历史截断、模式释放及 Run 预算耗尽遵循原生命周期。后续模型投影排除未配对的外层调用，已被截断的历史不补写消息。

## 7. 运行时验证与实施顺序

### 7.1 Phase 0 先验证运行时

[准入记录](OURO-PTC-Phase0.md) 覆盖 Python 3.14、Windows x64、Linux x86_64、macOS arm64 与 x86_64。仅准入 Monty 1.7.0 宿主管理方案。

| 验证项 | 通过条件 |
| --- | --- |
| 本地安装 | Python 3.14 在目标 Windows、Linux、macOS 架构上能用预编译包安装并运行，用户无需现场编译 Rust。关闭 PTC 时不依赖运行时可用性 |
| 编程能力 | 第 3 节示例、多分支提前返回、容器、字符串、排序、JSON 处理和外部调用暂停与回填可用。实测 `re` 等库的可用范围，只公布已支持能力 |
| 隔离、限制与取消 | 只开放受管工具请求。文件、网络、环境、宿主对象、进程、真实时间、随机源及休眠不可绕过宿主。死循环和内存超限可中断，取消可回收执行资源，不阻塞引擎处理其他会话 |
| 可重复性 | 对相同代码与输入在独立进程多次冷重建，对比请求次序、参数、资源引用、错误分支及最终值。约束无序遍历等非确定行为，覆盖不同进程哈希种子 |
| 成本 | 记录短程序启动时间、最大允许步数下的重建时间、多轮等待和大结果的峰值内存，据此确定首版固定限额 |

宿主限制代码大小、计算时间、内存、调用次数、交换字节和最终输出。每次重建也受计算限制，人工等待不占用解释器计算时间。恢复不能重置调用额度或将已交付的步骤重复计入调用次数和交换额度。Run、工具及委托预算继续独立生效。执行契约版本覆盖语言子集、返回格式和投影规则，升级时只接受语义兼容的重建。

[运行时适配器](../../ouro/adapters/monty.py) 为每次执行或重建独占一个工作进程。Monty 提供包含 `json`、`math` 和 `re` 在内的部分 Python 库。程序应使用确定的遍历顺序。隔离由 Monty 和宿主 OS 策略共同保证。禁止文件挂载、宿主名称解析、OS 回填、进程调用、时间和随机源。宿主只响应符合协议的 `call(name, arguments)`。取消时中断已核对归属的工作进程，等待协议任务和进程回收完成，不能直接取消底层协议任务。开启配置、准备启用 PTC 的默认请求及启动或重建程序时检查运行时。不可用时报告配置错误，保留引擎启动和设置修复能力。

源码 16 KiB，32 步，单步交换 256 KiB，累计 2 MiB，最终 JSON 64 KiB。交付最多 16 个去重资源、合计 20 MiB。解释器堆 16 MiB，递归 64 层，单段执行墙钟 250 ms，累计 1 s，请求超时 2 s，禁止休眠。

### 7.2 变更归属

遵循 [AGENTS.md](../../AGENTS.md) 和[现有依赖方向](../architecture/code-organization.md)。只为可替换的解释器增加一个端口。路由、轨迹匹配和结果转换先用纯函数表达，沿用当前 Run 状态、交互协议和账本。

| 变化 | 建议落点 |
| --- | --- |
| 默认通道、路由、已结算前缀和轨迹匹配 | `ouro/kernel/tool.py` 及相邻领域函数，仅依赖领域值和标准库 |
| 作者声明、配置读写和注册映射 | `ouro/config/tool_execution.py`、SDK、原生及插件适配器。CLI 和 TUI 共用配置 |
| 请求划分、Python 说明与准入绑定 | `ouro/app/context/` 和 `ouro/app/execution/pipeline.py`。Provider 沿用既有协议 |
| 共享分派、等待与结算 | `ouro/app/execution/tools.py`。保留 Native 调度，提取两条入口确实共用的行为 |
| 驱动程序、重建、回填及父结果发布 | `ouro/app/execution/programmatic.py`。由 `pipeline.py` 和 `engine.py` 分别从首次执行与恢复路径进入 |
| 解释器契约、实现与注入 | `ouro/kernel/ports/tools.py`、`ouro/adapters/`、[bootstrap.py](../../ouro/bootstrap.py)。具体运行时类型和依赖留在适配器 |
| 事务、资源和跨窗口事件 | SQLite 账本、现有会话服务、CLI 与 TUI。验证已有 JSON 字段、导入导出及等待标识的兼容性，再决定是否迁移 |

### 7.3 必须覆盖的回归场景

[内存替身](../../tests/app/test_programmatic.py) 和[进程边界](../../tests/app/test_programmatic_recovery.py) 验证结算时序。[真实运行时](../../tests/app/test_ptc_runtime.py) 验证示例、受限语言、审批改参、独占模式、跨进程重建与回收。[通道准入](../../tests/app/test_ptc_admission.py) 验证默认循环与自定义 Driver 的边界。

| 从真实入口复现 | 需要验证的事实 |
| --- | --- |
| [请求投影](../../tests/providers/test_tool_contract_projection.py)与动态发现 | 关闭时旧请求不变。开启后双向覆盖、删除覆盖后恢复继承、通道互斥、同名冲突、委托限制及跨通道拒绝生效。目录只出现一次并计入预算 |
| 同一工具经两条入口[审批和连续提问](../../tests/app/test_execution.py) | 单槽下可执行独占工具。审批改参后重启，旧 `wait_id` 无效。第二问回答后写入，轨迹偏移时写入次数为零。正常完成只提交一次模式变化，下一步拿到新激活信息 |
| [委托等待](../../tests/app/test_engine_lifecycle.py)和[动态替换](../../tests/app/test_dynamic_tool_groups.py) | 同步子任务只创建一次。撤权和绑定变化阻断当前请求，无关描述变化不影响恢复。新增工具无法进入旧程序 |
| [故障注入](../../tests/app/test_tool_process_boundaries.py) | 分别在开始、等待、观测、结算、回填和发布之间中断，检查数据库、Hook 次数和外部效果。父调用不会被普通恢复误中止，零步骤也能配对 |
| 业务错误与宿主拒绝 | 可继续的失败在重建前后得到相同值。父结果可成功且 `had_tool_error=true`。拒绝、实现故障及结果未知均阻止后续工具 |
| 大结构化结果和[媒体归属](../../tests/storage/test_tool_media_ownership.py) | 短文本加超大 `structured` 也触发交换限制。拒绝伪造引用。检查 Chat Completions、Responses、Anthropic Messages、上下文检查与压缩输入，均无只存在于中间结果的标记 |
| [取消与恢复](../../tests/app/test_recovery.py) | 覆盖无人值守、无限循环、等待取消、模式释放、导入后显式继续和运行时版本不兼容。无残留执行资源、越权操作或重复发布 |

用相同模型、任务和工具数据对照 Native 与 PTC，记录任务正确率、模型轮次、输入输出 Token、实际调用数、耗时、恢复耗时和存储增长。先核对正确性与副作用，再衡量收益。只有顺序 I/O 成为实测瓶颈时，才评估具有显式批次边界的 `call_many`。

### 7.4 本地接入对照

Windows x64、Python 3.14.6，使用相同的脚本化 Provider、真实文件工具和 SQLite。依次读取三份文件，第一份和第三份各有 6,300 个 ASCII 字符，第二份缺失。随后调用 `AskUser`，关闭引擎再重新打开，回答 B。Native 在一次响应中提交四项调用，PTC 在单个程序中按顺序请求。两组各三次均得到成功、失败、成功的读取顺序和同一回答，均为两轮模型请求、四次真实调用。PTC 仅向模型交付错误标志和回答。

| 入口 | 估算输入 / 输出 Token | 到首次挂起 | 继续至完成 | 数据库增长 |
| --- | ---: | ---: | ---: | ---: |
| Native | 14,568 / 201 | 87.5 ms | 38.4 ms | 104 KiB |
| PTC | 13,273 / 209 | 115.7 ms | 78.3 ms | 96 KiB |

时间为中位数，排除打开引擎和人工等待。数据库比较创建会话后与完成后关闭连接时的文件大小。输入使用请求检查的估算值，输出用相同字符估算法计算紧凑的 assistant 协议投影。该样本展示了减少中间文本和增加执行、重建耗时之间的取舍，无法推算在线模型的实际计费或任务成功率。

## 8. 设计依据

- [Anthropic 的实验](https://www.anthropic.com/research/advanced-tool-use)说明了程序内筛选中间数据的价值。[Claude PTC](https://platform.claude.com/docs/en/agents-and-tools/tool-use/programmatic-tool-calling) 展示了程序等待外部调用和回填结果的流程。
- [OpenAI PTC](https://developers.openai.com/api/docs/guides/tools-programmatic-tool-calling) 展示了输入输出契约和先发现、后编排的组合方式。[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/core/tool-registry-ptc/README.md) 展示了按决策固定绑定和复用嵌套调用策略的做法。
- [Pydantic AI Code Mode](https://ai.pydantic.dev/harness/code-mode/) 提供受限 Python 编排的参考。OURO 的持久化和恢复行为遵循本地引擎的[会话连续性](../architecture/session-continuity.md)约定。

# 预置供应商配置

配置事实来源：[模板目录](../../ouro/config/provider_templates/)、[OpenCode Go 端点](../../ouro/config/provider_templates/opencode_go.py)；各模板通过 `verified_on` 记录核对日期。

预置目录覆盖通用、编程、多模态及成本敏感场景。CLI 的 `ouro provider templates` 显示当前目录。
端点声明模型 ID、上下文预算、输出预算、工具调用、图像/音频/视频输入、流式输出、结构化输出与思考配置。
启用条件与配置方式见[输入模态契约](provider-configuration.md#输入模态契约)。
OpenRouter 等聚合平台通过 `custom` 与兼容协议配置。

## 模型目录与官方依据

表格描述 OURO 模板在所选接口和媒体编码方式下启用的输入能力；服务可用性取决于厂商、账户和区域。

| 模板 | 默认模型 | 官方依据 |
|---|---|---|
| OpenAI / Codex | `gpt-6.2-sol` | [API 模型](https://developers.openai.com/api/docs/models/gpt-6.2-sol)、[订阅目录](https://learn.chatgpt.com/docs/models) |
| Anthropic | `claude-sonnet-5-5` | [模型目录](https://platform.claude.com/docs/en/models/overview)、[思考模式](https://platform.claude.com/docs/en/build-with-claude/thinking) |
| Gemini | `gemini-4-hydrogen` | [模型目录](https://aistudio.google.com/docs/models)、[思考档位](https://aistudio.google.com/docs/thinking)、[兼容接口](https://aistudio.google.com/docs/openai) |
| DeepSeek | `deepseek-v4-pro` | [模型与限制](https://api-docs.deepseek.com/quick_start/pricing/)、[思考模式](https://api-docs.deepseek.com/guides/thinking_mode/) |
| Qwen | `qwen4-max` | [Qwen4 Max](https://help.aliyun.com/zh/model-studio/qwen4-max)、[模型选择](https://help.aliyun.com/zh/model-studio/text-generation-model)、[视觉能力](https://help.aliyun.com/zh/model-studio/vision) |
| Kimi | `kimi-k3.1-pro` | [模型目录](https://platform.kimi.ai/docs/models)、[K3 档位](https://platform.kimi.ai/docs/guide/use-reasoning-effort) |
| GLM | `glm-5.3` | [模型目录](https://docs.bigmodel.cn/cn/guide/start/model-overview) |
| Grok | `grok-4.7` | [模型说明](https://docs.x.ai/developers/grok-4-7)、[Chat Completions](https://docs.x.ai/developers/model-capabilities/legacy/chat-completions) |
| Mistral | `mistral-large-4-0` | [模型目录](https://docs.mistral.ai/models)、[Large 4](https://docs.mistral.ai/models/mistral-large-4-0)、[推理格式](https://docs.mistral.ai/studio/conversations/reasoning) |
| MiniMax | `MiniMax-M3` | [OpenAI 接口](https://platform.minimax.cn/docs/api-reference/text-openai-api)、[参数与预算](https://platform.minimax.cn/docs/api-reference/text-chat-openai) |
| Doubao | `doubao-seed-2-1-pro-260915` | [模型目录](https://console.volcengine.com/ark/region:cn-beijing/docs/model-list)、[思考模式](https://console.volcengine.com/ark/region:cn-beijing/docs/deep-thinking) |
| Cohere | `command-a-plus-05-2026` | [模型说明](https://docs.cohere.com/docs/command-a-plus)、[OpenAI 接口](https://docs.cohere.com/docs/compatibility-api) |
| OpenCode Go（三个协议） | `kimi-k3` / `gpt-6-luna` / `minimax-m3` | [Go 端点与客户端要求](https://opencode.ai/docs/go/)、[Models.dev Go 目录](https://models.dev/api.json) |

## 连接配置

| 类型 | Base URL | 协议 | 凭据 |
|---|---|---|---|
| `openai` | `https://api.openai.com/v1` | Responses | `OPENAI_API_KEY` |
| `openai-codex` | `https://chatgpt.com/backend-api/codex` | Responses | 浏览器订阅认证 |
| `anthropic` | `https://api.anthropic.com` | Anthropic Messages | `ANTHROPIC_API_KEY` |
| `gemini` | `https://generativelanguage.googleapis.com/v1beta/openai` | Chat Completions | `GEMINI_API_KEY` |
| `deepseek` | `https://api.deepseek.com` | Chat Completions | `DEEPSEEK_API_KEY` |
| `qwen` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | Chat Completions | `DASHSCOPE_API_KEY` |
| `kimi` | `https://api.moonshot.ai/v1` | Chat Completions | `MOONSHOT_API_KEY` |
| `glm` | `https://open.bigmodel.cn/api/paas/v4` | Chat Completions | `ZAI_API_KEY` |
| `grok` | `https://api.x.ai/v1` | Chat Completions | `XAI_API_KEY` |
| `mistral` | `https://api.mistral.ai/v1` | Chat Completions | `MISTRAL_API_KEY` |
| `minimax` | `https://api.minimax.cn/v1` | Chat Completions | `MINIMAX_API_KEY` |
| `doubao` | `https://ark.cn-beijing.volces.com/api/v3` | Chat Completions | `ARK_API_KEY` |
| `cohere` | `https://api.cohere.ai/compatibility/v1` | Chat Completions | `COHERE_API_KEY` |
| `opencode-go` | `https://opencode.ai/inference/go/openai/v1` | Chat Completions | `OPENCODE_API_KEY` |
| `opencode-go-responses` | `https://opencode.ai/inference/go/openai/v1` | Responses | `OPENCODE_API_KEY` |
| `opencode-go-messages` | `https://opencode.ai/inference/go/anthropic/v1` | Anthropic Messages，路径 `/messages` | `OPENCODE_API_KEY` |

Responses、Chat Completions 和 Anthropic Messages 的默认 API 路径分别为 `/responses`、`/chat/completions` 和 `/v1/messages`；
OpenCode Go Messages 的 Base URL 已包含 `/v1`，因此模板显式使用 `/messages`。
API Key 必须与模板所选平台、区域匹配。MiniMax 使用中国站，豆包使用北京区域；豆包模型需先在方舟开通。

## 端点字段

以下详情表中的上下文与输出预算以 token 为单位；输入模态列省略所有端点均支持的文本，
图片、音频、视频分别对应 `supports_image_input`、`supports_audio_input`、`supports_video_input`，
“—”表示仅启用文本。结构化输出列对应 `supports_structured_output`。所有预置端点均支持工具调用和流式输出。

音频使用 WAV/MP3 的 `input_audio`，视频使用 MP4 的 `video_url` Base64 data URI。
预置开关要求模型、所选服务接口和 OURO 本地附件编码同时可用；原生接口或 URL 输入能力不自动启用该开关。
视频输入不保证识别音轨，媒体大小、时长与数量还受厂商限制。

`context_window` 用于上下文规划；`max_output_tokens` 是可空的请求输出上限。Chat Completions 与 Responses 模板默认不配置上限；Messages 模板保留显式有限值以满足协议必填字段。表中的“不限制”表示空值，不建模服务端输出额度。Codex 订阅的有限配置仅用于本地规划。
表中的思考默认值对应 `reasoning.capability.default`；effort 为开启思考时可选的等级。
配置了 `reasoning_text_field` 的 Chat Completions 端点在没有可用原生续接时用该字段发送上下文中每条 assistant 消息的思考文本，空思考显式编码为空字符串，包括切换模型后继续会话的请求。

## OpenAI API 与订阅

`openai`（API Key）提供十个模型，`openai-codex`（浏览器订阅）提供九个。两个模板默认使用 `gpt-6.2-sol`。
GPT-6.2 Astra 和 Sol 端点均配置 `system_prompt_message_role="developer"`，让固定系统指令参与输入前缀缓存。[OpenAI 提示缓存文档](https://developers.openai.com/api/docs/guides/prompt-caching)

表中的模型 ID 与实例 Endpoint ID 不同：创建实例时 OURO 生成 `provider_...` 和 `endpoint_...`，模板模型 ID 作为 `model_id` 保存，不能直接拼成实例路由。

| 模型 ID / 官方参考资料 | API 模板声明的 effort | 订阅模板声明的 effort |
|---|---|---|
| [gpt-6.2-astra](https://developers.openai.com/api/docs/models/gpt-6.2-astra) | low、medium、high、xhigh、max | low、medium、high、xhigh、max |
| [gpt-6.2-sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol) | low、medium、high、xhigh、max | low、medium、high、xhigh、max |
| [gpt-5.5](https://developers.openai.com/api/docs/models/gpt-5.5) | none、low、medium、high、xhigh | 已退役 |
| [gpt-5.6-luna](https://developers.openai.com/api/docs/models/gpt-5.6-luna) | none、low、medium、high、xhigh、max | low、medium、high、xhigh、max |
| [gpt-5.6-terra](https://developers.openai.com/api/docs/models/gpt-5.6-terra) | none、low、medium、high、xhigh、max | low、medium、high、xhigh、max |
| [gpt-5.6-sol](https://developers.openai.com/api/docs/models/gpt-5.6-sol) | none、low、medium、high、xhigh、max | low、medium、high、xhigh、max |
| [gpt-6-astra](https://developers.openai.com/api/docs/models/gpt-6-astra) | low、medium、high、xhigh、max | low、medium、high、xhigh、max |
| [gpt-6.1-sol](https://developers.openai.com/api/docs/models/gpt-6.1-sol) | low、medium、high、xhigh、max | low、medium、high、xhigh、max |
| [gpt-6-sol](https://developers.openai.com/api/docs/models/gpt-6-sol) | none、low、medium、high、xhigh、max | low、medium、high、xhigh、max |
| [gpt-6-luna](https://developers.openai.com/api/docs/models/gpt-6-luna) | none、low、medium、high、xhigh、max | low、medium、high、xhigh、max |

API 模板的 `none` 映射到 OURO 的 reasoning disabled。GPT-6.2 Astra、GPT-6.2 Sol、GPT-6 Astra 和 GPT-6.1 Sol 始终开启思考。
两套模板默认使用 medium，订阅模板不提供关闭思考选项。Codex 的 Ultra 涉及多代理执行，不属于单请求 effort；见[官方模型与等级说明](https://learn.chatgpt.com/docs/models)。
模板独立声明 `supported_summaries=["auto"]` 与 `default.summary="auto"`；统一编码器按 profile 将摘要请求和 effort 组合为原生
`reasoning: {effort: ..., summary: "auto"}`，展示返回的摘要，完整加密 reasoning 由 opaque 续接保存。

### 预算与能力

两个模板均使用 Responses。API 地址为 `https://api.openai.com/v1/responses`；订阅使用
受限服务目标与浏览器认证。预制模板不设置 temperature、top_p、top_logprobs；参数映射以当前模板和 adapter 为准。

| 配置 | API Key 模板 | 订阅模板 |
|---|---|---|
| context_window | 1,050,000，本地规划值 | 1,050,000，本地规划值 |
| max_output_tokens | 不限制，省略请求字段 | 不限制，省略请求字段 |
| 文本 / 流式 / 函数工具 | 开启 | 开启 |
| 结构化输出 | 开启，Responses text.format | 未声明支持 |
| 图像输入 | 开启，使用 Responses input_image | 开启，使用同一 Responses 图像编码 |
| 音频 / 视频输入 | 关闭 | 关闭 |
| 计费 | API 用量计费 | 订阅归属，未取得价格时金额未知 |

模板数值用于 OURO 的上下文规划与请求控制。两套模板的 GPT-6.2 端点均采用模型原生上下文窗口。

static 认证的 opaque 重放绑定认证实例生命周期；重建 API Key adapter 后通过通用聊天与工具帧继续任务，
不发送旧 opaque 状态。浏览器订阅使用稳定账户 scope，跨进程可重放兼容状态。详细边界见
[Responses 规格](responses-codec.md)。

GPT-5.5 的订阅服务可用期截至 2026-10-14，OpenAI API 不受影响，见[官方退役说明](https://learn.chatgpt.com/docs/models#gpt-55-retirement)。
OURO 遇到失败不会自动回退到付费 API 或其他模型。

## Anthropic

| 模型 ID | 上下文 | 输出预算 | 输入模态 | 结构化输出 | 思考开关 / 默认 | effort |
|---|---:|---:|---|---|---|---|
| `claude-fable-5-2` | 1,000,000 | 32,768 | 图片 | 关闭 | 始终开启 / high | low、medium、high、xhigh、max |
| `claude-fable-5-1` | 1,000,000 | 32,768 | 图片 | 关闭 | 始终开启 / high | low、medium、high、xhigh、max |
| `claude-sonnet-5-5`（默认） | 1,000,000 | 32,768 | 图片 | 关闭 | 始终开启 / high | low、medium、high、xhigh、max |
| `claude-opus-5-5` | 1,000,000 | 32,768 | 图片 | 关闭 | 始终开启 / medium | low、medium、high、xhigh、max |
| `claude-haiku-5-5` | 1,000,000 | 32,768 | 图片 | 关闭 | 可切换，默认开启 / medium | low、medium、high、xhigh、max |

请求使用 `thinking.type=adaptive` 与 `output_config.effort`。Haiku 关闭思考时发送
`thinking.type=disabled` 和 `output_config.effort=medium`；其余端点不提供关闭选项。
模板独立声明 `supported_summaries=["summarized", "omitted"]` 与 `default.summary="summarized"`，profile 以 `thinking.display=summarized`
请求可读摘要；opaque continuation 保存完整、有序的 assistant 内容，
包括带签名的 thinking 块，用于普通多轮与工具续接。

## Gemini

| 模型 ID | 上下文 | 输出预算 | 输入模态 | 结构化输出 | 思考开关 / 默认 | effort |
|---|---:|---:|---|---|---|---|
| `gemini-4-carbon` | 1,048,576 | 不限制 | 图片、音频 | 开启 | 始终开启 / medium | low、medium、high |
| `gemini-4-neon` | 1,048,576 | 不限制 | 图片、音频 | 开启 | 始终开启 / high | low、medium、high、xhigh |
| `gemini-4-hydrogen`（默认） | 1,048,576 | 不限制 | 图片、音频 | 开启 | 始终开启 / high | low、medium、high、xhigh |
| `gemini-4-argon` | 1,048,576 | 不限制 | 图片、音频 | 开启 | 始终开启 / medium | low、medium、high |
| `gemini-3.8-flash` | 1,048,576 | 不限制 | 图片、音频 | 开启 | 始终开启 / medium | low、medium、high |
| `gemini-3.1-pro-preview` | 1,048,576 | 不限制 | 图片、音频 | 开启 | 始终开启 / high | low、medium、high |
| `gemini-3.5-flash-lite` | 1,048,576 | 不限制 | 图片、音频 | 开启 | 始终开启 / minimal | minimal、low、medium、high |

Gemini 端点均启用 WAV/MP3 音频输入，使用官方 Chat Completions 兼容接口的 `input_audio`。
视频输入关闭：官方兼容接口未声明 `video_url` 输入。
能力依据：[兼容接口音频输入](https://aistudio.google.com/docs/openai#audio-understanding)、
[4 Carbon](https://aistudio.google.com/docs/models/gemini-4-carbon)、
[4 Neon](https://aistudio.google.com/docs/models/gemini-4-neon)、
[4 Hydrogen](https://aistudio.google.com/docs/models/gemini-4-hydrogen)、
[4 Argon](https://aistudio.google.com/docs/models/gemini-4-argon)、
[3.8 Flash](https://ai.google.dev/gemini-api/docs/models/gemini-3.8-flash)、
[3.1 Pro](https://ai.google.dev/gemini-api/docs/models/gemini-3.1-pro-preview)、
[3.5 Flash-Lite](https://ai.google.dev/gemini-api/docs/models/gemini-3.5-flash-lite)。

通过 Chat Completions 兼容接口发送 `reasoning_effort`。模板未声明历史思考文本字段。

## DeepSeek

| 模型 ID | 上下文 | 输出预算 | 输入模态 | 结构化输出 | 思考开关 / 默认 | effort |
|---|---:|---:|---|---|---|---|
| `deepseek-v4-pro`（默认） | 1,000,000 | 不限制 | — | 开启 | 可切换，默认开启 / high | low、high、max |
| `deepseek-flash` | 1,000,000 | 不限制 | 图片 | 开启 | 可切换，默认开启 / high | low、high、max |

`deepseek-flash` 使用 `image_url` 接收图片 Base64 data URI；`deepseek-v4-pro` 为文本模型。
依据：[模型能力表](https://api-docs.deepseek.com/quick_start/pricing/)、
[图片输入接口](https://api-docs.deepseek.com/guides/vision/)。

使用 `thinking.type=enabled/disabled` 切换思考，开启时通过 `reasoning_effort` 选择等级。
历史思考通过 `reasoning_content` 回传。DeepSeek 在带 `tools` 的请求中使用历史思考。

## Qwen

| 模型 ID | 上下文 | 输出预算 | 输入模态 | 结构化输出 | 思考开关 / 默认 | effort |
|---|---:|---:|---|---|---|---|
| `qwen4-max`（默认） | 1,000,000 | 不限制 | 图片、视频 | 开启 | 可切换，默认开启 / high | low、high、xhigh |
| `qwen3.8-max` | 1,000,000 | 不限制 | 图片、视频 | 开启 | 可切换，默认开启 / xhigh | low、medium、xhigh |
| `qwen3.8-flash` | 1,000,000 | 不限制 | 图片、视频 | 开启 | 可切换，默认开启 / xhigh | low、medium、xhigh |
| `qwen3.7-plus` | 1,000,000 | 不限制 | 图片、视频 | 开启 | 可切换，默认开启 | — |

Qwen 端点均通过 `video_url` 扩展启用 MP4 视频输入。
[视频接口文档](https://www.alibabacloud.com/help/en/model-studio/vision)规定 Base64 视频小于 10 MB，
服务端还限制时长、分辨率与帧数；OURO 本地准备上限不替代这些限制。

使用 `enable_thinking` 控制开关，`preserve_thinking` 随开关设置为相同布尔值。4 Max、3.8 Max 与 3.8 Flash 通过
`reasoning_effort` 选择等级。思考输出为文本，普通多轮与工具轮次通过 `reasoning_content` 续接。

## Kimi

| 模型 ID | 上下文 | 输出预算 | 输入模态 | 结构化输出 | 思考开关 / 默认 | effort |
|---|---:|---:|---|---|---|---|
| `kimi-k3.1-pro`（默认） | 1,048,576 | 不限制 | 图片、视频 | 开启 | 始终开启 / max | low、high、max |
| `kimi-k3.1-pro-highspeed` | 1,048,576 | 不限制 | 图片、视频 | 开启 | 始终开启 / max | low、high、max |
| `kimi-k3` | 1,048,576 | 不限制 | 图片、视频 | 开启 | 始终开启 / max | low、high、max |

Kimi 端点均通过 `video_url.url` 接收 MP4 Base64 data URI。
模型支持范围见[视觉输入](https://platform.kimi.com/docs/guide/use-kimi-vision-model)，
编码格式见[Chat Completions API](https://platform.kimi.com/docs/api/chat)。

K3.1 Pro 与 K3 使用顶层 `reasoning_effort`，并通过 `reasoning_content` 回传历史思考。
K2.6 和 K2.7 Code 系列已停止向新注册用户开放，存量账户仍可在退役前调用。见[官方模型目录](https://platform.kimi.ai/docs/models)。

## GLM

| 模型 ID | 上下文 | 输出预算 | 输入模态 | 结构化输出 | 思考开关 / 默认 | effort |
|---|---:|---:|---|---|---|---|
| `glm-5.3`（默认） | 1,000,000 | 不限制 | — | 开启 | 始终开启 / max | low、high、max |
| `glm-5.3-flash` | 1,000,000 | 不限制 | 图片 | 开启 | 始终开启 / max | low、high、max |
| `glm-5.3-flashx` | 1,000,000 | 不限制 | 图片 | 开启 | 始终开启 / max | low、high、max |
| `glm-5.2` | 1,000,000 | 不限制 | — | 开启 | 可切换，默认开启 | — |
| `glm-5-turbo` | 200,000 | 不限制 | — | 开启 | 可切换，默认开启 | — |
| `glm-5v-turbo` | 200,000 | 不限制 | 图片 | 关闭 | 可切换，默认开启 | — |

[GLM-5.3-Flash 与 FlashX](https://docs.bigmodel.cn/cn/guide/models/vlm/glm-5.3-flash) 和
[GLM-5V-Turbo](https://docs.bigmodel.cn/cn/guide/models/vlm/glm-5v-turbo) 原生支持视频，
但官方[接口文档](https://docs.bigmodel.cn/api-reference/模型-api/对话补全)仅声明视频 URL，
[示例仓库](https://github.com/zai-org/GLM-V/blob/main/skills/glmv-caption/SKILL.md#supported-input-types)明确视频不接受 Base64。
预置视频输入关闭，以匹配 OURO 本地附件的编码方式。

使用 `thinking.type=enabled/disabled`。5.3、5.3 Flash 与 FlashX 固定 enabled，并通过 `reasoning_effort` 选择等级。
除 5.3 外，端点在开启思考时设置 `thinking.clear_thinking=false`。思考输出为文本，普通多轮与工具轮次通过 `reasoning_content` 续接。

## Grok

| 模型 ID | 上下文 | 输出预算 | 输入模态 | 结构化输出 | 思考开关 / 默认 | effort |
|---|---:|---:|---|---|---|---|
| `grok-4.7`（默认） | 500,000 | 不限制 | 图片 | 开启 | 始终开启 / high | low、medium、high、xhigh |

通过 `reasoning_effort` 选择等级。模板使用仍可调用的旧版 Chat Completions；xAI 将加密思考续接放在
[Responses API](https://docs.x.ai/developers/model-capabilities/text/reasoning) 中。

## Mistral

| 模型 ID | 上下文 | 输出预算 | 输入模态 | 结构化输出 | 思考开关 / 默认 | effort |
|---|---:|---:|---|---|---|---|
| `mistral-medium-3-5`（已弃用） | 256,000 | 不限制 | 图片 | 开启 | 可切换，默认关闭 | high |
| `mistral-small-2603` | 256,000 | 不限制 | 图片 | 开启 | 可切换，默认关闭 | high |
| `mistral-large-4-0`（默认） | 1,000,000 | 不限制 | 图片 | 开启 | 始终开启 / low | low、medium、high |

Small 4 和 Medium 3.5 在关闭思考时发送 `reasoning_effort=none`。Large 4 默认使用正式版支持的最低档位 `low`。
Mistral 的思考续接使用 `content` 内的 thinking chunk，当前适配器仅提取其中的回答文本。

## MiniMax

| 模型 ID | 上下文 | 输出预算 | 输入模态 | 结构化输出 | 思考开关 / 默认 | effort |
|---|---:|---:|---|---|---|---|
| `MiniMax-M3`（默认） | 1,000,000 | 不限制 | 图片、视频 | 关闭 | 可切换，默认开启 | — |
| `MiniMax-M3.1-Flash` | 1,000,000 | 不限制 | 图片、视频 | 关闭 | 始终开启 / max | low、medium、high、xhigh、max |

M3 与 M3.1 Flash 通过 `image_url` 和 `video_url` 接收图片、视频 Base64 输入。
服务端图片上限为 10 MB，URL 或 Base64 视频上限为 50 MB，请求体上限为 64 MB，见
[官方兼容接口](https://platform.minimax.cn/docs/api-reference/text-openai-api#多模态输入)。

M3 使用 `thinking.type=adaptive/disabled`；M3.1 Flash 使用 `reasoning_effort`。
两个端点均发送 `reasoning_split=true`，并通过 `reasoning_content` 回传历史思考。

## 豆包

| 模型 ID | 上下文 | 输出预算 | 输入模态 | 结构化输出 | 思考开关 / 默认 | effort |
|---|---:|---:|---|---|---|---|
| `doubao-seed-2-1-pro-260915`（默认） | 1,048,576 | 不限制 | 图片、视频 | 开启 | 可切换，默认开启 / high | low、medium、high |
| `doubao-seed-evolving` | 1,048,576 | 不限制 | 图片、视频 | 开启 | 可切换，默认开启 / high | low、medium、high |
| `doubao-seed-2-1-lite-260915` | 1,048,576 | 不限制 | 图片、音频、视频 | 开启 | 可切换，默认开启 / high | low、medium、high |
| `doubao-seed-2-1-turbo-260628` | 262,144 | 不限制 | 图片、视频 | 开启 | 可切换，默认开启 / high | low、medium、high |

各端点通过 `video_url` 接收视频。Lite 另通过 `input_audio.data` 和 `format=wav/mp3` 接收音频。
Seed Evolving 是方舟持续更新的模型。能力范围见[模型目录](https://console.volcengine.com/ark/region:cn-beijing/docs/model-list)和
[Seed Evolving 技术说明](https://console.volcengine.com/ark/region:cn-beijing/docs/latest-model)。
编码依据：[Chat API](https://docs.volcengine.com/docs/ark/chat-api?lang=zh)、
[音频输入](https://docs.volcengine.com/docs/ark/audio-understanding?lang=zh)。

使用 `thinking.type=enabled/disabled` 切换思考，开启时通过 `reasoning_effort` 选择等级。方舟将 `minimal` 解释为关闭思考。
Chat Completions adapter 展示并回传 `reasoning_content`。对于返回加密思考原文的模型，多轮工具调用使用摘要续接，推理效果受此限制。

## Cohere

| 模型 ID | 上下文 | 输出预算 | 输入模态 | 结构化输出 | 思考开关 / 默认 | effort |
|---|---:|---:|---|---|---|---|
| `command-a-plus-05-2026`（默认） | 128,000 | 不限制 | 图片 | 开启 | 可切换，默认开启 / high | high |

使用 `reasoning_effort=high/none` 映射思考开关。适配器读取响应中的可读思考；模板未声明历史思考文本字段。

## 使用方式

```powershell
uv run --frozen ouro provider templates --home ./.ouro-dev
uv run --frozen ouro provider templates minimax --home ./.ouro-dev --json
uv run --frozen ouro provider add "MiniMax" --type minimax --home ./.ouro-dev --json
uv run --frozen ouro provider list --home ./.ouro-dev --json
```

创建命令装载整组预置端点，并从上表所列环境变量获取 API Key。订阅实例使用独立持久凭据，流程见
[订阅使用指南](../guides/subscriptions.md)。从命令输出取得 Provider ID 与 Endpoint ID，路由格式为 `<provider_id>/<endpoint_id>`。
创建、更新和替换操作见[配置指南](../guides/providers.md)；模板文件与版本契约见[供应商模板规格](provider-templates.md)。

## OpenCode Go

三个模板按 OpenCode Go 公布的原生协议划分，核对日期为 2026-11-19。模板收录三个协议下可用的当前模型。
Gemini 4 Argon 的原生路由使用 Google 协议。目录为本地预制数据，启动与模型调用不访问远程模型目录。

模型 ID、协议和服务地址来自 [Go 官方文档](https://opencode.ai/docs/go/)；上下文、
工具、输入模态和结构化输出声明来自 OpenCode 使用的 [Models.dev](https://opencode.ai/docs/models/)
中 `opencode-go` 专属条目（[数据 API](https://models.dev/api.json)）。不将直连厂商的模型配置套用到 Go。

三个模板默认声明 `x-opencode-session: {"source": "context", "key": "session.id"}`，
每次请求解析为当前 OURO 会话 ID；恢复会话沿用同一 ID，独立会话使用不同 ID。
协议适配器默认发送 `User-Agent: ouro/<version>`。API Key 在创建实例时输入，或显式绑定 `OPENCODE_API_KEY`。
密钥和会话运行值均不属于模板内容。

Chat Completions 与 Responses 模板不配置输出上限，Messages 模板显式配置 32,768 tokens。服务输出额度不进入 OURO 的配置模型；
官方单列的输入上限保存为 `metadata.provider_input_limit`，它是参考信息，不是独立的本地输入限额。
所有端点支持工具调用与流式输出。

输入能力按 Go 与 OURO 编码方式的交集启用：表中“图片”表示已启用图片附件；音频和视频均关闭。
Models.dev 的模型模态声明不单独证明 Go 接受 OURO 的 `input_audio` / Base64 `video_url` 编码；
Messages 和 Responses 适配器本身也仅编码图片。Messages 的结构化输出关闭，因为当前 OURO 适配器不编码该功能。

思考默认交由 Go 服务决定；模板不声明未经 Go 文档确认的开关或 effort 档位，
`reasoning.capability.activation=unsupported` 表示不提供本地思考控制，并不表示模型没有推理能力。
Chat Completions 端点按 Models.dev 中 `opencode-go` 的 `interleaved.field` 声明回传字段。
Responses 与 Messages 端点沿用各自的原生续接格式。

### OpenCode Go (Chat Completions)

模板 ID：`opencode-go`；默认模型：`kimi-k3`。

| 模型 ID | 上下文 | OURO 输出上限 | OURO 图片输入 | OURO 结构化输出 |
|---|---:|---:|---|---|
| `glm-5.3-flash` | 1,000,000 | 不限制 | 开启 | 开启 |
| `glm-5.3` | 1,000,000 | 不限制 | 关闭 | 开启 |
| `glm-5.2` | 1,000,000 | 不限制 | 关闭 | 开启 |
| `kimi-k3.1-pro` | 1,048,576 | 不限制 | 开启 | 开启 |
| `kimi-k3` | 1,048,576 | 不限制 | 开启 | 开启 |
| `kimi-k2.7-code` | 262,144 | 不限制 | 开启 | 开启 |
| `longcat-2.0` | 1,000,000 | 不限制 | 关闭 | 关闭 |
| `deepseek-v4.1-flash` | 1,000,000 | 不限制 | 开启 | 开启 |
| `deepseek-v4-pro` | 1,000,000 | 不限制 | 关闭 | 开启 |
| `mimo-v2.6-flash` | 1,048,576 | 不限制 | 开启 | 关闭 |
| `mimo-v2.6-pro` | 1,048,576 | 不限制 | 开启 | 关闭 |
| `mimo-v2.5` | 1,000,000 | 不限制 | 开启 | 关闭 |
| `mimo-v2.5-pro` | 1,048,576 | 不限制 | 关闭 | 关闭 |
| `minimax-m3.1-flash` | 1,000,000 | 不限制 | 开启 | 关闭 |
| `hy4` | 1,048,576 | 不限制 | 开启 | 关闭 |
| `hy4-flash-free` | 1,048,576 | 不限制 | 开启 | 关闭 |
| `hy4-preview` | 1,024,000 | 不限制 | 关闭 | 关闭 |
| `hy3` | 256,000 | 不限制 | 关闭 | 关闭 |
| `step-5-preview` | 1,000,000 | 不限制 | 开启 | 开启 |
| `beam-free` | 1,048,576 | 不限制 | 关闭 | 开启 |
| `iceman-contributor-free` | 262,144 | 不限制 | 关闭 | 关闭 |
| `longcat-2.5-free` | 1,000,000 | 不限制 | 开启 | 关闭 |

### OpenCode Go (Responses)

模板 ID：`opencode-go-responses`；默认模型：`gpt-6-luna`。

| 模型 ID | 上下文 | OURO 输出上限 | OURO 图片输入 | OURO 结构化输出 |
|---|---:|---:|---|---|
| `grok-4.7` | 500,000 | 不限制 | 开启 | 开启 |
| `gpt-6-luna` | 1,050,000 | 不限制 | 开启 | 开启 |
| `gpt-5.6-luna` | 1,050,000 | 不限制 | 开启 | 开启 |
| `muse-spark-1.3-contributor` | 1,048,576 | 不限制 | 开启 | 开启 |
| `muse-spark-1.2-contributor` | 1,048,576 | 不限制 | 开启 | 开启 |

### OpenCode Go (Messages)

模板 ID：`opencode-go-messages`；默认模型：`minimax-m3`。

| 模型 ID | 上下文 | OURO 输出上限 | OURO 图片输入 | OURO 结构化输出 |
|---|---:|---:|---|---|
| `claude-haiku-5-5` | 1,000,000 | 32,768 | 开启 | 关闭 |
| `minimax-m3` | 1,000,000 | 32,768 | 开启 | 关闭 |
| `qwen4-max` | 1,000,000 | 32,768 | 开启 | 关闭 |
| `qwen3.8-max` | 1,000,000 | 32,768 | 开启 | 关闭 |
| `qwen3.8-flash` | 1,000,000 | 32,768 | 开启 | 关闭 |
| `qwen3.7-plus` | 1,000,000 | 32,768 | 开启 | 关闭 |

Go 的服务可用性、临时免费模型、区域限制和使用额度由 OpenCode 决定；
Muse Spark Contributor 的输入和输出可能用于模型训练，具体数据政策以 [Go 隐私说明](https://opencode.ai/docs/go/#privacy)为准。

# codeagent-gateway

面向华为内部 CodeAgent 模型服务的独立、轻量 API 网关。Python 3.11+，运行时只使用标准库；不依赖 Umeko，也不包含 Agent Runtime 或 GUI。工具执行、文件访问和任务循环由客户端负责。

## 当前状态

Chat Completions 已改为独立的协议透传通道；Messages / Responses 仍为文本和工具调用适配器。仅接入 CodeAgent，内置 W3 登录、模型目录与推理连接配置。

**本地模拟测试通过不代表公司内网或 Codex / Claude Code 已经验收。** W3 登录根据 Provider 0.1.9 源码独立实现，仍需在内网验证。Chat Completions 的请求/响应保真与上游模型能力是两回事；不把字段透传视为模型已支持该能力，也不承诺 Codex / Claude Code 已完整兼容。

| API | 请求路径 | 客户端 base URL 通常填写 |
| --- | --- | --- |
| Chat Completions | `/v1/chat/completions` | `http://127.0.0.1:8787/v1` |
| Anthropic Messages | `/v1/messages` | `http://127.0.0.1:8787` |
| Responses | `/v1/responses` | `http://127.0.0.1:8787/v1` |

这三个标准请求路径都有 `/v1`；SDK 是否自动补上 `/v1` 不同，因此不能给所有客户端机械填写同一个 base URL。Messages 支持 `?beta=true` 等查询字符串。

## Windows 上运行

安装 Python 3.11+，下载本仓库并进入目录。以下命令在 PowerShell 中逐行执行；不需要行末续行符。在源码目录可直接运行，无需安装 Python 依赖。

### 初始化与登录

无需准备 Provider ZIP，直接执行：

```powershell
python -m codeagent_gateway start
```

- 默认自动选择服务，无需了解区域。新登录时保存用户详情返回的有效 region（y/yellow、g/green），自动模式优先使用该区域；旧会话或没有有效 region 时才依次检查推理地址 TCP 端口，连接超时 2 秒。选中区域作为 area 请求头；显式区域配置优先。旧会话可继续使用，无需为此重新登录。TCP 连通不代表 TLS、鉴权或模型推理一定成功。
- 仅排障时使用 `init --region yellow` 或 `green`。已有配置不会自动修改；此前生成的配置可将 `"region"` 改为 `"auto"`，旧版 `w3.inference_base` 覆盖项需一并删除。
- `init` 创建本地配置；已有配置不会覆盖。W3 接入逻辑和服务地址已纳入代码，不加载外部 Provider。
- `start` 自动创建缺失配置、复用或刷新本地会话，必要时提示登录，然后查询模型目录并启动服务。已有配置不会覆盖，目录 404 不会误触发重新登录。
- 登录时输入 W3 账号，密码隐藏输入；密码留空直接打开浏览器，输入密码则尝试 SSO 授权，遇到 MFA 转浏览器。密码不写入配置、会话或日志。
- `login` 可用于主动重新登录；`init`、`models`、`serve` 保留为排障命令，日常只需 `start`。
- 登录后自动获取并显示账号可用的真实模型 ID，不要求选择默认模型，也不写入模型映射。
- `serve` 自动获取模型目录，客户端通过 `/v1/models` 获取并选择真实模型，不需要编辑网关 JSON。若客户端不支持模型列表，需要在客户端填写真实模型 ID。
- 客户端 API key 随便填写，例如 `local`；也允许不传。网关不生成或校验本地客户端 key，旧配置中的 `gateway_key` 会被忽略。
- 单独查看或刷新模型目录可执行 `python -m codeagent_gateway models`。登录已成功但目录查询失败时，可通过该命令重试，不必重新登录。

保持 `serve` 终端运行，停止用 Ctrl+C。不提供别名设置或 CLI 默认模型选择。

可选安装方式为 `python -m pip install .`，之后可用 `codeagent-gateway` 代替 `python -m codeagent_gateway`。指定其他配置文件时，全局参数放在子命令前：`python -m codeagent_gateway --config C:\path\gateway.json serve`。

## Chat Completions 支持范围

本轮完善的是 **`POST /v1/chat/completions` 创建推理请求**。请求参数不再经过文本白名单筛选，返回字段也不再按最小文本结构重建。

| 内容 | 网关行为 |
| --- | --- |
| 消息历史 | 保留 system/developer/user/assistant/tool/function 角色、name、空 content、tool_call_id、reasoning_content 等字段 |
| 多模态 | 保留文本、图片 URL/base64、音频和文件内容块；网关不下载或转换附件 |
| 工具 | tools/tool_choice/parallel_tool_calls、strict schema、旧 functions/function_call 及工具结果原样传递；流式 arguments 逐段返回 |
| 生成参数 | temperature、top_p、stop、seed、penalties、logit_bias、max_tokens/max_completion_tokens、n 等保留，不再强制 n=1 |
| 输出格式 | response_format 的 json_object/json_schema、strict、音频输出设置等传给上游；约束是否生效取决于上游 |
| 推理 | 不再强制关闭 thinking；保留 reasoning_content 等响应字段。reasoning_effort 独立保留；没有任何思考控制时兼容补充 enable_thinking，显式开关和模型默认开关优先。布尔开关不能保证 high/medium/low 等级语义 |
| 响应信息 | 保留原始 ID、时间、模型、多个 choices、拒绝信息、annotations、logprobs、usage 明细、system_fingerprint、service_tier 及扩展字段 |
| 流式 | 保留各 choice 的 delta、工具参数片段、结束原因、usage chunk；支持 stream_options，检查各 choice 结束及 `[DONE]` |
| 非流式 | 上游 JSON 响应直接返回；若上游忽略 stream:false 而返回 SSE，则聚合文本、推理、工具调用和 logprobs |
| 异常 | HTTP 4xx/5xx 状态与数字 Retry-After 保留；推理 HTTP 错误保留原始正文（最多 64 KiB）。开始输出后发生错误会发错误数据帧，不补成功结束标记 |

上游若忽略 `stream:true` 返回 JSON，网关会转为 SSE，但无法提前输出尚未收到的内容。正常 SSE 流中的未知扩展字段保留；SSE 聚合为 JSON 时，未知扩展字段的增量语义无法一概保证，需实测。

网关不执行工具、不验证模型生成的每个工具参数是否满足 schema，也不替客户端决定是否执行工具。客户端必须等完整调用与结束状态后执行；`length` 截断、`content_filter` 和拒绝信息不会被伪装为正常文本完成。

**边界：** 当前没有 Chat Completions 的存储/查询/修改/删除功能，`store:true` 明确拒绝；不提供文件上传、音频生成等独立 OpenAI 服务端端点。引用文件 ID 需要上游认识该 ID。请求体限制 8 MiB，Chat 响应限制 32 MiB，SSE 单行 1 MiB/事件 2 MiB；客户端请求暂不支持 Transfer-Encoding: chunked。上游不提供 usage 时不伪造 token 计数。不保证内部模型支持图片、音频、结构化输出、多个候选或全部参数；不支持时由上游报错，不静默删除参数或降级。

## Messages 当前支持与边界

`/v1/messages` 使用独立适配器，支持文本、多轮函数工具调用、流式和非流式返回：

- 转换独立 system、文本块、tool_use 与 tool_result；工具结果保留调用 ID，检查结果是否完整配对、是否重复。失败工具结果附加明确错误标记。工具结果支持文本及图片；图片转入紧随工具结果的用户消息，并标注原调用 ID。保留图文内容，不以占位符替代图片。
- 支持 tool_choice 的 auto / any / none / tool，以及 disable_parallel_tool_use。工具 strict 字段透传；是否执行严格约束由上游决定。
- 文本实时转为 Messages 内容块事件。工具分片按调用索引收集，支持多个调用交错、名称分片及末块同时包含内容和结束原因。工具 ID、完整工具名和参数首片就绪后开始实时输出当前工具参数；交错的其他调用暂存，当前调用校验结束后按序输出。工具内容块均为暂定结果，客户端必须等待成功 message_stop 后执行；截断或 JSON 错误不补成功结束事件。不会用空对象替代无效 JSON。
- 上游流必须有结束原因和 `[DONE]`；工具缺少 ID、ID 冲突、工具未知、JSON 无效或连接中断时明确报错，不补成功 message_stop。纯文本长度截断以 max_tokens 结束；若已输出工具参数后发生截断，发送错误并中断，不让客户端把半截调用当作成功。content_filter / refusal 暂以明确错误返回，不伪装成正常回答。
- 流式请求向上游请求 usage，使用最终用量更新 message_delta。初始 message_start 使用 0 占位；若上游最终仍未提供某个用量字段，保留 0 并输出调试说明，不代表实际零消耗。尚无可靠的内部模型 token 计数器。
- HTTP 与流内错误使用 Anthropic error 对象类型。上游 HTTP 状态保留，模型请求始终由本机客户端驱动，网关不执行工具。

图片输入支持 URL 和 base64（JPEG/PNG/GIF/WebP），转换为 Chat Completions 的 image_url。网关不下载 URL，不读取本机文件；是否能访问图片、是否具备视觉能力由内部模型服务决定。文件 ID、PDF 和图片输出尚不支持。原有请求体 8 MiB 上限仍适用，包含 base64 编码后的体积。

结构化输出支持 `output_config.format` 或旧版 `output_format` 的 JSON Schema，转换为上游 `response_format.json_schema` 并指定 strict。上游是否支持并遵守 schema 仍需实机确认，网关没有独立 JSON Schema 校验器。

`output_config.effort` 接受 low / medium / high / xhigh / max（或 null），可与 format 同时使用。根据官方企业客户端最终发送逻辑，顶层 effort 映射为独立的 reasoning_effort，不伪造 token 预算，也不覆盖 thinking 开关；省略 thinking 时仍默认关闭。接受字段不保证每个模型都执行对应强度，需实机确认。`top_k` 接受非负整数并转发，与官方捕获请求保持一致，采样效果由模型决定。完整自定义工具的 `defer_loading:true` 降级为提前加载（可能增加上下文），`allowed_callers:["direct"]` 按普通工具处理，`input_examples` 保留在工具描述中。服务端工具搜索、代码执行、container、mcp_servers 仍明确拒绝，不能仅删除字段后假装执行。cache_control 仅作为缓存提示忽略，不承诺缓存效果；metadata 不发往推理服务。stop_sequences 会转发，但上游只返回 stop 时无法确定匹配的是哪条停止序列，因此不伪造 stop_sequence。缺少 max_tokens 时暂兼容旧客户端使用默认 4096。

`POST http://127.0.0.1:8787/v1/messages/count_tokens` 提供**本地文本粗估**：计入系统指令、工具 schema、调用/结果历史及结构化输出 schema，将转换后 JSON 的 UTF-8 字节数按 3 字节/token 折算并加消息开销。它不是 CodeAgent 官方计数，也不是模型 tokenizer；不同语言、代码和模型会产生明显误差，不能保证不超上下文。响应头 `X-CodeAgent-Token-Count: estimated-text-utf8-v1` 和终端提示标明估算；不发起额外模型调用，不用估算值替换推理响应里的 usage。图片计数明确返回不支持，不猜图片 token 数。

Claude Code 自动压缩、beta 功能及完整实机流程仍需后续验收。本轮不声称完整 Anthropic API 兼容。上下文编辑支持范围见下文，未覆盖全部 Anthropic beta 行为。

实现参考：[Anthropic 流式规范](https://platform.claude.com/docs/en/build-with-claude/streaming)、[LiteLLM Messages adapters](https://github.com/BerriAI/litellm/tree/main/litellm/llms/anthropic/messages/adapters)。参考协议和边界处理思路，未复制或引入第三方实现及运行依赖。

### Thinking（实验性适配）

Messages 支持 `thinking.type` 为 `enabled` / `adaptive` / `disabled`，映射至内部 `enable_thinking` 开关。上游 `reasoning_content`（或字符串 `reasoning`）映射成 thinking_delta；普通文本保持 text_delta。`budget_tokens` 仅校验类型并提示，不作为内部模型的硬限制，adaptive 也不代表实现了 Anthropic 自适应预算。

上游 `thinking: {content, signature}` 转换为 Messages thinking 块及 signature_delta；签名按原值保留，不做本地验证，不生成随机占位签名。没有上游签名的 reasoning_content 使用空 signature。结构化 thinking 与 reasoning 别名同时存在时优先结构化文本，避免重复。

下一轮：带非空 signature 的单个 thinking 块恢复为 assistant.thinking 对象，无签名内容恢复为 assistant.reasoning_content。一个 assistant 消息中的多个带签名块或有/无签名混合无法无损表示为单个上游对象，明确拒绝；redacted_thinking 和供应商专属 thinking_blocks 仍未支持。签名是否支持隐藏文本后的回传、模型是否接受该历史形式，仍需实机验证。

`thinking.display` 支持 `summarized`、`omitted` 和降级处理的 `updates`：前者返回上游已有思考文本，不额外调用摘要模型；omitted 返回空思考文本，保留上游已有签名（没有则为空），不泄露隐藏文本；不承诺具备 Anthropic 加密思考回传能力。`updates` 回退为普通 thinking 输出，保留上游已有思考文本，不伪造独立进度摘要；只在 debug 模式记录适配提示。客户端界面是否展示取决于 harness。以上均不改变思考开关；`disabled` 不接受 display。未知 thinking/output_config 子字段的错误会列出字段名。

### 上下文管理（实验性适配）

长对话摘要、自动压缩和 transcript 管理由客户端 harness 负责。网关不额外调用模型生成摘要，不实现 compact_20260112 或 compaction 内容块；收到这些请求明确报错，不静默忽略。客户端生成的普通文本摘要与保留历史按正常消息转换，不自动截断。

保留以下客户端明确请求的上下文编辑，不自动触发，不持久化会话：

- **旧思考清理**：支持 `clear_thinking_20251015`，默认保留当前轮；可用 `keep: {"type": "thinking_turns", "value": N}` 保留最近 N 轮（N ≥ 1），或 `keep: "all"` / `{"type": "all"}` 全部保留。纯工具结果回传不另起一轮，普通用户消息开启新轮；只移除过期思考块，保留正文和工具调用。组合策略时须放在第一项。保留下来的思考仍遵循下述签名兼容限制。
- **旧工具结果清理**：支持 `context_management.edits` 中的 `clear_tool_uses_20250919`，包括 `trigger`（input_tokens 或 tool_uses）、`keep`、`exclude_tools`、`clear_at_least`。默认估算达到 100000 token 时保留最近 3 个可清理结果，旧结果换成明确的清理占位文字；调用 ID、调用参数和结果的错误标志保留。`clear_tool_inputs` 仅接受 false。不模拟 LiteLLM 的所有提供商特例。
- 思考和工具清理通过 context_management.applied_edits 返回结果；其中 token 数以及所有 token 触发阈值均为 UTF-8 本地粗估，实际 tokenizer 可能不同。涉及图片的 token 触发暂拒绝，不把 base64 长度当作图片 token 数。计数接口不会为了估算主动调用摘要模型。

示例（客户端请求字段，不需要改 gateway.json）：

```json
"context_management": {
  "edits": [
    {"type": "clear_tool_uses_20250919", "trigger": {"type": "tool_uses", "value": 20}, "keep": {"type": "tool_uses", "value": 3}}
  ]
}
```

这些是网关实现的兼容子集，不是 CodeAgent 原生能力。模型上下文容量和客户端 beta 行为仍需内网验收。

## Responses 当前边界

Responses 已补齐第一批 Codex 适配，仍需 Codex 实机验收：

- `reasoning.effort` 映射为 `reasoning_effort` 与 `enable_thinking`；不再强制关闭显式请求的思考。强度等级的实际效果依赖内部模型。未指定时仍默认关闭思考。
- 接受 Codex 的 `reasoning.context`（`auto` / `current_turn` / `all_turns`）。参考 LiteLLM 的 Chat Completions 转换，仅向上游发送可映射参数；context 不透传、不触发历史裁剪，保留客户端提供的明文推理历史，不承诺原生推理上下文控制。未知 reasoning 字段会在错误中列出字段名。
- 上游 `thinking.content` / `reasoning_content` / `reasoning` 文本转换为 reasoning item 和 `response.reasoning_summary_*` 流式事件。这里承载上游已经返回的思考文本，不额外调用模型生成摘要，也不承诺 concise/detailed 长度控制。支持明文 reasoning 历史回传，与同轮正文、函数调用合并；真实上游 thinking 签名通过版本化 JSON 载体放入 `encrypted_content` 回传（不是加密），恢复原始 thinking 对象；不支持 OpenAI 原生加密推理。
- 支持 `text.format` 的 text、json_object、json_schema，转换为 Chat Completions `response_format`；是否严格遵守 schema 依赖上游模型。`text.verbosity` 接受为提示，不保证执行。
- 支持输入图片的 HTTP(S) URL、base64 data URI，以及工具结果中的图片；网关不下载图片，工具结果图片放入后续 user 消息。file_id、文件和视频输入暂不支持。
- 普通函数和 custom tools 可多轮回传；校验调用 ID 配对，合并同轮多个调用。custom tools 通过 `{ "input": "..." }` 函数参数转换；提供的 lark/regex grammar 会写入工具说明供模型遵循，不声称上游执行 grammar 约束。普通函数工具实时发送参数分片，支持并行调用；ID/名称尚未确定时暂存分片，确定后继续发送。custom 工具仍收齐 JSON 包装并解码后返回原始文本。所有工具仅在上游正常结束且全部参数验证通过后发送完成事件。
- 请求上游流式 usage；保留 cached_tokens、reasoning_tokens 明细。Responses 的 input_tokens 保留包含缓存的总输入量（与 Messages 的计数规则不同）；没有 usage 时返回 null，不伪造零消耗。
- 支持 Codex Responses Lite 的 `input.additional_tools` 与 namespace 内的 function/custom 工具：按工具身份合并增量声明，后定义覆盖前定义；转换为上游工具列表。命名空间工具使用稳定、长度受限的内部名称，响应及历史回放恢复原始 namespace/name，支持指定工具选择。完整匹配 Codex 默认开发者撤销通知时，按历史顺序撤销工具；其他自然语言原样保留；客户端执行的工具搜索见下文；服务端托管工具仍未支持。
- 要求上游 finish_reason 和 SSE `[DONE]` 正常收尾；断流、无效工具参数不发送成功完成事件。纯文本输出长度截断返回 incomplete；已发送函数参数分片后发生截断则明确报错，不发送工具完成或 response.completed。客户端必须等待工具完成事件，不能仅凭 delta 执行工具。
- 无状态；发送完整历史，使用 `store:false`。不支持 previous_response_id、后台任务、压缩端点、WebSocket、服务端内置工具、Computer Use。自动历史截断明确拒绝，压缩交给客户端 harness。

参考并核对了 [LiteLLM Responses 请求转换](https://github.com/BerriAI/litellm/blob/main/litellm/responses/litellm_completion_transformation/transformation.py)、[流式适配器](https://github.com/BerriAI/litellm/blob/main/litellm/responses/litellm_completion_transformation/streaming_iterator.py)、[Codex 请求定义](https://github.com/openai/codex/blob/main/codex-rs/codex-api/src/common.rs) 和 [历史消息类型](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/models.rs)。独立实现转换逻辑，没有引入 LiteLLM 运行依赖。服务端状态、托管工具等不是本地网关的必备功能；不能以支持这些字段的数量衡量 Codex 适配是否完成。

Responses Lite 的工具声明依据 [Codex 请求样例](https://github.com/openai/codex/blob/main/codex-rs/core/tests/suite/responses_lite.rs) 与 [增量声明实现](https://github.com/openai/codex/blob/main/codex-rs/core/src/context/world_state/top_level_tools.rs)；namespace 展平参考 LiteLLM。已检查的 LiteLLM 转换文件没有直接处理 `additional_tools`，因此不将它宣称为 LiteLLM 已提供的兼容能力。

三个推理接口共用取消与等待处理：

- 客户端关闭连接后，网关约每 250 毫秒检测一次，停止继续交付结果，并对已建立的上游连接执行 shutdown，以打断等待响应头或读取响应。只有后台请求实际退出后才释放并发名额，避免取消后残留任务无限堆积。客户端的“停止”按钮需实际关闭 HTTP 连接才能触发。
- DNS 解析、TCP 建连及 TLS 握手阶段不保证立即中断；这些阶段完成或失败后会检查取消状态，不再继续发送推理请求。关闭连接是否停止内部模型计算取决于 CodeAgent 服务端。
- 连续 30 秒未收到可交付结果时，终端显示等待时长。流式响应开始后，空闲期间每 15 秒发送 SSE 注释心跳，不生成假 token，不计入 usage。首个有效事件之前不提前发送 HTTP 200，保留上游 HTTP 错误状态。
- `request_timeout` 为请求总时限，默认 600 秒，可在 gateway.json 中调整（大于 0，最多 86400 秒），包含流式输出时间。超时后停止上游连接：尚未开始响应时返回 HTTP 504；已开始 SSE 时发送错误事件并关闭，不发送成功结束标记。
- 原有 `timeout`（默认 120 秒）仍是单次网络操作超时，与总时限独立，可能先于总时限触发。下游心跳不延长上游网络操作超时。

## 配置与诊断

默认只监听 `127.0.0.1:8787`，不校验客户端 API key。任意 Bearer / x-api-key 值或不传 key 均可，本地 key 不会转发给内部服务；W3 认证保持独立。不提供公网部署模式。

- `GET /health`：网关是否启动，不检查上游。
- `GET /v1/models`：查询上游并返回真实模型，不要求客户端密钥。
- `models` 命令：真正查询上游目录；目录成功不代表推理权限也成功。
- `max_concurrent` 默认 3，超限返回 429；不假定上游账号一定有 3 并发权限。
- Chat Completions 默认使用客户端或上游的输出长度设置，不再强加 4096；可选 `max_output_tokens` 仅在客户端未传长度参数时生效。Messages / Responses 的默认值仍为 4096。
- 默认不使用环境代理。确需代理时设置 `environment_proxy: true`；内部 CA 可通过 `ca_file` 指定 PEM 证书文件，不关闭 TLS 校验。
- 日志仅包含路由、耗时和错误类别，不打印请求正文或密钥。HTTP 401/403 检查认证和权限，404 检查模型/路径，502 检查网络、证书或上游协议。

会话保存在配置旁的 `session.json`。Windows 使用当前用户 DPAPI；其他系统以权限 0600 保存，**不是加密存储**。请勿提交配置、会话或密钥。W3 会话临近过期时自动刷新；刷新失败需重新 `login`，暂不在 401 后自动重放推理请求。删除会话文件并重启可清除本地登录，但不撤销服务端令牌。

## 验证与下一步

```powershell
python -m unittest discover -s tests -v
```

测试使用本机模拟 HTTP 上游和模拟 W3 响应，不访问公司服务。普通测试无需额外依赖；安装 `python -m pip install -r tests/requirements-sdk.txt` 后还会运行官方 OpenAI Python SDK 的 JSON/流式工具/异常兼容测试。SDK 仅用于测试，不是网关运行依赖。CI 配置覆盖 Windows/Linux 和 Python 3.11/3.13；以实际 Actions 运行结果为准。

内网验收顺序：登录 → 模型目录 → 简单文本 → 流式文本 → 工具调用/回传 → 目标客户端多步文件任务。先保存脱敏请求形状和错误类别，再补齐客户端实际需要的协议差异；不要以一次聊天成功判断 Agent 兼容。

W3 登录沿用 Provider 的授权、轮询、用户验证和刷新端点；原 ZIP 是图像识别还原件，不能将字符细节视为可靠原始源码。现按实机截图使用带 `?` 的授权 URL、`redirectUrl` 令牌字段，以及 TCP 连通性选区；不再依据还原件判断原 Provider 存在递归缺陷。此私人仓库内置原 Provider 的服务地址及 OAuth 客户端标识，不包含用户账号、模型 ID 或密钥。原 ZIP 仅作为开发参考，不是安装或运行依赖。

### 本轮实机验收建议

更新代码后重启 `serve`。已登录且有配置时无需重新 `init`。先用支持 Chat Completions 的客户端，base URL 填 `http://127.0.0.1:8787/v1`，API key 随便填，例如 `local`，模型从列表中选择真实 ID。

依次验证普通聊天、流式长回答、读取文件工具调用和结果回传，再按模型能力测试图片、推理、JSON schema。若出错，记录客户端版本、模型 ID、HTTP 状态和错误类别；不要发送密钥或业务文件内容。Codex / Claude Code 的 Responses / Messages 兼容性留待后续专门验收。

协议参考：[创建 Chat Completion](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)、[流式事件](https://developers.openai.com/api/reference/resources/chat/subresources/completions/streaming-events)。

登录诊断：`W3 [token]` 表示等待/领取浏览器授权令牌，`W3 [verify]` 表示已领到令牌、正在验证账号。浏览器显示授权成功不等于 CLI 已取得并验证令牌；HTTP 400 会显示失败端点，不盲目重试。登录接口 Cookie 只保存在进程内，不读取浏览器 Cookie。此修复补齐原 Provider 的 Cookie 处理，是否解决特定内网登录失败仍需实测。

模型目录路径使用实机确认的 `/chat/modles?checkUserPermission=TRUE`（服务端就是这个拼写），仅用于 api_base 的模型目录查询，不向推理地址发送目录探测。密码登录新增流程尚待内网验证；浏览器登录仍使用已修正的 `redirectUrl`。

启动时会逐行显示真实模型 ID、上游报告的上下文/输入/输出 token 上限和各客户端完整 base URL。上游未报告的限制显示未知，不猜测默认长度；`/v1/models` 同时保留这些扩展元数据，但客户端不一定自动读取。API key 可随便填写，无需随下载覆盖或初始化重新配置。VS Code 的静态提示/工具超预算错误可能发生在发请求前：应核对客户端上下文和输出预留，减少不必要的 MCP 工具，并用新会话重试。

命令行默认使用中文提示：启动时列出真实模型 ID、上游报告的 token 上限和客户端完整地址；每次推理只显示收到请求、完成耗时或错误。错误保留 HTTP 状态和原始错误详情，方便定位。

排障时运行 `codeagent-gateway start --debug`（单独启动服务可用 `serve --debug`）。TCP 连接、请求体读取、上游响应阶段、自动选区和模型路由转换仅在调试模式显示。日志不记录聊天正文、密码或认证头。

终端支持时自动使用少量状态颜色，无额外依赖；重定向输出或设置 `NO_COLOR` 时使用纯文本。不支持 ANSI 的 Windows 终端也自动回退为纯文本。

Auto 模型：网关保留模型目录中的内部路由元数据，并按实机截图解析 `isAutoRoute` / `autoRouteTo` 和顶层或 `customConfig` 内的 `route_models` 字典条目（两层均支持 JSON 字符串）。排除 classifier，按 large → medium → small 优先选目标，否则使用第一个有效候选。不根据模型名称猜测路由，不要求用户填写别名；调试日志会记录入口模型到实际目标的转换。缺少目标、不可识别路由或自指路由明确报错。已按原版 Provider 截图补齐 `modelParam` 默认参数合并（支持对象及 JSON 字符串）：入口模型 → 实际目标模型 → 客户端请求，后者优先。默认参数仅保留在内部，不要求用户配置，也不允许其注入消息、工具或流式设置。显式思考设置会清理冲突的模型默认值；`reasoning_effort` 作为独立参数保留。各模型的 customConfig.enable_thinking 覆盖该模型 modelParam 开关，customConfig.reasoning_effort 仅补该模型缺省值；再按入口 → 目标 → 客户端合并。入口或实际路由模型的 customConfig.enable_thinking 严格为 true 时，最终请求强制 enable_thinking=true，避免标题等关闭思考的请求被上游拒绝；其他情况仍保留客户端显式设置优先。Chat Completions 未指定思考设置时保留模型默认值，不沿用旧 Umeko 界面的“省略即关闭”约定；Messages 默认关闭；Responses 通过 reasoning.effort 控制思考。

### Claude 请求兼容复查（2026-12-03）

本次核对了请求解析、上下文编辑、工具定义与结果、thinking 回传及流式输出。参考 LiteLLM 的按提供商能力转换、Claude Code Router 的提前加载工具降级，以及 claude-code-proxy 的参数透传；这些项目通用后端的能力不直接视为 CodeAgent 已支持。

| 字段/行为 | 网关处理及边界 |
| --- | --- |
| output_config.format + effort | 可同时提交；schema 转换，顶层 effort 映射 reasoning_effort，不保证所有模型执行精确等级 |
| thinking enabled/adaptive/disabled、budget_tokens、display | 开关转换，预算提示，显示/隐藏输出；不支持 between_tools；updates 回退普通 thinking 输出 |
| clear_thinking、clear_tool_uses | 按上述规则执行；compact 明确拒绝，由 harness 管理摘要 |
| custom tools、strict、tool_choice、并行调用 | 转换；完整 deferred 定义提前加载，direct caller 可用，examples 写入描述 |
| cache_control、metadata、service_tier、speed、beta 请求头 | 不作为上游执行能力传递；不承诺缓存、服务优先级或快速模式 |
| top_k / tool_stream | top_k 校验后转发；流式工具请求默认 tool_stream:true，保留显式或目录默认值 |
| 服务端工具、程序化调用、tool_reference、PDF/file ID、redacted 加密思考 | 仍无对应实现，不能无损降级，明确拒绝；不自动执行工具或抓取文件 |
| Messages/count_tokens | 共用请求转换和上下文编辑；仅支持文本粗估 |

参考来源：[LiteLLM 转换实现](https://github.com/BerriAI/litellm/blob/main/litellm/llms/anthropic/messages/adapters/transformation.py)、[CCR 延迟工具兼容](https://github.com/musistudio/claude-code-router/blob/main/docs/src/content/docs/en/configuration/providers.md#deferred-tool-loading-compatibility)、[claude-code-proxy](https://github.com/1rgs/claude-code-proxy/blob/main/server.py)、[Anthropic thinking](https://platform.claude.com/docs/en/build-with-claude/thinking)、[工具字段参考](https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-reference)。没有引入这些项目作为运行依赖。此次为源码审查和本地验证，完整 Claude harness 内网任务仍需实机验收。

Messages 也接受消息数组中的 system/developer 文本指令（developer 按 system 传递，保留消息位置），以及新版 effort-only system 消息（空 content + output_config.effort）。后者校验后按 effort 提示降级，不作为空对话发送，也不打断工具结果配对。普通文本摘要按消息原样处理，不触发历史删除。未知角色、未知 display 值会在报错中显示索引和实际值，不打印消息正文。

新版格式依据：[逐轮 effort](https://platform.claude.com/docs/en/build-with-claude/effort-per-message)、[thinking 显示控制](https://platform.claude.com/docs/en/build-with-claude/thinking)。接受这些格式不等于 CodeAgent 原生支持 Anthropic beta 能力。

Messages 用量按标准 OpenAI 计数约定映射：`prompt_tokens` 包含 `prompt_tokens_details.cached_tokens` 时，`input_tokens = prompt_tokens - cached_tokens`，同时返回 `cache_read_input_tokens`，避免重复计数；缺失缓存统计时不猜测。不推断未提供的缓存创建用量，不改变 Chat Completions 原始 usage。此规则依赖上游遵守标准 OpenAI 计数语义；内部扩展字段未确认前不擅自映射。

### 上游可靠性与模型路由

- 部门信息使用 `depart` 和 `x-agent-user-department` 请求头。
- 模型目录保留服务端原始 `apiBaseUrl`。实际目标模型地址优先于 Auto 入口地址；没有地址时继续使用账号区域主机的 `/api/v2/chat/completions`。目录地址作为完整 base URL，只补 `/chat/completions`；已包含该端点时不重复拼接。仅接受内置 CodeAgent 主机或 w3 配置中明确指定主机的标准 HTTPS 地址，未知主机明确报错，不将 W3 凭据发送过去。字段缺失时不会假装它由服务端返回，也不推断官方客户端是否另外注入过地址。
- 请求触发模型目录刷新，间隔五分钟；`/v1/models` 和 models 命令主动刷新。成功目录存入配置旁的 `catalog-cache.json`，Windows 使用与会话相同的 DPAPI 保护。临时网络故障或 HTTP 429/500/502/503/504 时，可以使用同账号、同 API 环境、同区域且未超过一天的缓存，并打印提示。认证或权限错误不使用缓存绕过；缓存不包含登录令牌。
- 推理只对明确返回的 HTTP 429/500/502/503/504 最多重试两次，默认等待 1、2 秒；优先遵循 Retry-After 秒数或 HTTP 日期，等待超过 30 秒则交由客户端处理。等待可取消，计入请求总时限。不重试网络超时、已开始的响应流、普通 4xx，也不自动换模型。客户端 harness 自己可能还有重试，因此端到端次数可能更多。
- `need-switch-model:true/1` 明确提示模型不可用并停止本层重试；HTTP 499 标记为上游取消，不冒称一定由本地用户触发。
- HTTP 推理错误显示上游原始正文（JSON 或非 JSON），保留错误码、参数值和请求标识，不再替换为 [identifier]。最多读取 64 KiB 正文，超限明确标记截断；终端控制字符转义显示。仅失败路径处理，不增加成功请求开销，不写 dump 文件，不记录认证请求头。登录凭据交接的诊断策略独立保留。未实现服务端排队协议。

### 连接复用与请求追踪

- 直连推理使用有上限的 HTTP/1.1 连接池：每个地址最多保留 3 条空闲连接，总共最多 12 条，空闲超过 30 秒或探测到失效时丢弃。连接由单个请求独占；完整读完才可回池，取消、读取失败或未读完的连接直接关闭。服务端关闭连接时正常新建连接，不保证每次都能复用。
- SSE `[DONE]` 后最多额外等待 200 毫秒读取 HTTP 分块结束标志；未能完整收尾就关闭连接，不强行复用。取消控制会在归还连接前解除绑定，避免旧请求取消影响新请求。服务器退出时清理空闲连接。
- OAuth、模型目录仍走原有传输；启用 `environment_proxy` 时保留原有代理传输，不启用本轮连接池。不新增依赖，不实现 HTTP/2 或请求压缩；复用失败不会触发不确定的请求重放。
- 每个入站推理请求生成一个 `x-snap-traceid`，网关内部重试复用；每次上游 HTTP 尝试重新生成 16 位十六进制 `x-snap-span-id`。客户端重新发送请求会产生新 traceid，不猜测它是否属于重试。
- 接受客户端 `session-id`（[Codex 源码](https://github.com/openai/codex/blob/main/codex-rs/codex-api/src/requests/headers.rs)）或显式 `x-session-id` 中的有效 UUID，作为上游 `X-session-id`；后者优先。缺失或无效时省略，不把整个进程当成一个会话，不根据提示词或模型猜测。Messages 请求还支持已核对的 VS Code Claude 客户端格式：将 `metadata.user_id` JSON 字符串解析为对象，只提取其中有效 UUID 格式的 `session_id`。优先级为 `x-session-id` → `session-id` → 此 body 字段；不使用 device_id、account_uuid 或 parent_session_id，不转发整个 user_id。缺失、非字符串、非对象、无效 JSON 或超过 4096 字符时忽略此会话来源，不影响正常聊天。
- 主推理改用 `x-codeagent-request-kind`，默认 `main_conversation`；system/developer 文本包含官方标题模板 `Generate a concise, sentence-case title (3-7 words)` 时为 `title_generation`。这是已知客户端的模板匹配，不声称能识别任意标题请求。推理不再发送 `x-innercc-request-kind:chat`；其余认证和目录请求头保持原有流程。
- 不伪造 hash3、签名时间戳、kernel-version，也不单独启用排队头。请求头规则依据提供的官方客户端代码片段，服务端实际接收行为仍需内网验证。

Responses 实机联调前补充：参考 LiteLLM 的 custom tool 适配保留 grammar 说明；自定义工具输入仍完整解码后交付，保留原始换行、引号与 Unicode，不将错误 JSON 当成可执行补丁。完成事件按 output_index 顺序发送，与最终 output 数组一致。流式中途失败使用 `response.failed`，保留 response ID、连续 sequence_number 与错误说明；非流式/响应头发出前继续返回正常 HTTP 错误。依据 [Codex SSE 消费端](https://github.com/openai/codex/blob/main/codex-rs/codex-api/src/sse/responses.rs) 与 [错误解析](https://github.com/openai/codex/blob/main/codex-rs/codex-api/src/sse/responses_error.rs)，普通 error 事件并不能让所有自定义错误码被客户端正确处理。

Computer Use 边界：客户端以普通 function/custom 工具提供浏览器、截图、点击等能力时，走现有工具调用及图片回传；视觉操作仍要求所选模型支持图像理解。原生 computer 工具及 computer_call/computer_call_output 暂不支持，网关本身不操作桌面。namespace 工具、服务端 tool_search 和动态工具发现仍未适配，不能声称覆盖 Codex 所有工具模式。

### Codex 桌面端远程模型目录

`GET /codex/models` 返回 Codex 的 `models` 元数据数组，模型 ID 来自当前账号的上游目录，沿用现有目录刷新与缓存机制。`/v1/models` 继续保持 OpenAI/Anthropic 模型列表格式。支持客户端附带 `client_version` 查询参数；当前输出通用基础字段，不根据版本猜测能力。

从本地 `models.json` 切换时，删除顶层 `model_catalog_json` 配置，在现有 provider 表内添加：

```toml
[model_providers.codeagent]
name = "CodeAgent Gateway"
base_url = "http://127.0.0.1:8787/v1"
model_catalog_url = "http://127.0.0.1:8787/codex/models"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
```

合并到已有表，不能重复定义。顶层 `model`、`model_provider = "codeagent"`、`web_search = "disabled"` 保留在所有表之前。重启桌面客户端，在模型选择器中选择真实模型 ID。若未拉取目录，检查 `features.api_key_model_discovery` 是否被关闭，或是否仍有生效的本地 `model_catalog_json` 覆盖配置。

基础指令来自固定版本的 Codex `gpt-6.2-sol`，仅将开头 GPT-6 身份改成通用 AI coding agent；来源与 Apache-2.0 许可见 `codeagent_gateway/assets/CODEX_NOTICE` 和 `CODEX_LICENSE`。同时输出兼容 `base_instructions` 和新 `model_messages.instructions_template`。不复制 GPT 的能力参数：仅转换上游明确声明的推理默认值与开关，不猜测完整档位范围；输入声明为文本，不启用原生搜索或 Responses Lite；工具输出截断预算采用官方最小示例的 10000 tokens。仅当上游明确提供 context_window 时发布上下文窗口，否则由客户端默认处理，不能将客户端默认值理解为模型真实上限。

### Responses 工具搜索与拒绝输出

支持 `tool_choice.allowed_tools` 的 auto/required 模式：筛选本轮上游工具列表，并校验上游不能调用列表外的工具；指定工具和 none 也检查实际返回调用。支持 function/custom 名称及 namespace 选择。

支持 `tool_search` 的 `execution:client` 路径：搜索声明包装成普通函数，返回 `tool_search_call` 交客户端执行；下一轮将配对的 `tool_search_output.tools` 合入可调用目录。启用客户端搜索时不提前暴露 defer_loading 工具，保留 namespace 与顶层延迟工具的身份；没有搜索声明时延续完整工具定义直接可用的行为。搜索调用收齐并验证参数后才返回，不模拟服务端搜索。依据 LiteLLM 的 `client_tool_search.py` 和 Codex 的 `ToolSearchCall/ToolSearchOutput` 类型实现。

上游 refusal 转成 refusal 内容块及 `response.refusal.delta/done`，历史回传转换为 assistant 文本；content_filter 转成 incomplete，原因 content_filter。被过滤或截断的工具调用不发送可执行完成事件。显式 phase 保留并区分消息边界；上游未提供时不推断。真实 thinking 签名支持同模型回放。Codex 默认工具撤销通知按顺序处理，后续声明可恢复。详见 [两轮改动实机验收](docs/responses-validation.md)。

Responses 进一步支持 `partial_answer` 阶段、明文 `agent_message` 来源保留、按历史最后更新覆盖请求基线的 `configuration_update.reasoning.effort`，以及客户端执行的 `local_shell` 声明、调用生成和历史结果配对。agent 消息以标注身份的文本数据适配；不声明原生多 agent 角色。shell 参数校验完成后才交给客户端执行，网关不执行命令。模型目录不自动启用未经验证的 effort 档位。最小请求与限制见[实机验收补充](docs/responses-validation.md#补充phaseagent-消息配置更新与旧-shell)。

`/codex/models` 自动转换上游 `customConfig`（对象或 JSON 字符串）中的明确思考默认值：`reasoning_effort` 发布为已知可选项和默认值；存在布尔 `enable_thinking` 时可提供 `none` 关闭项，false 默认关闭。只有 enable_thinking=true 而没有明确 effort 时不猜测开启档位，仍保留空列表。完整低/中/高等范围不能从单个默认值推导；官方客户端另有 settings.modelCapabilities 配置，该数据尚未接入。每个 supported_reasoning_levels 条目生成必填 description。未知档位不改名或猜测（例如不把 max 自动映射为 xhigh）。使用本地 model_catalog_json 的客户端需重新保存目录 JSON 并重启才能看到变化。

思考强制开启规则适用于 Messages、Responses、Chat Completions，包括 Auto 路由。仅 customConfig 中的布尔 true 触发；modelParam、字符串 "true"、数字 1 不触发。支持 customConfig 本身为 JSON 字符串。此规则不改写 reasoning_effort，也不改变 thinking.display 的输出展示策略。

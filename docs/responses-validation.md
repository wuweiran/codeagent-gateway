# Responses 两轮改动的实机验收

更新网关后重启 `python -m codeagent_gateway start --debug`，Codex 新建会话。
使用 `/v1/models` 中的真实模型 ID；模型目录配置沿用已经能工作的配置。
这两轮不需要开启新的网关开关，也没有开启服务端排队或视觉降级。

## 先用 Codex 做三个场景

1. **普通工具往返与增量声明**：在空的临时目录要求“创建 hello.py，运行它，然后修改为输出中文，再运行验证”。应能连续执行工具、回传结果并继续回答；不能出现 additional_tools、namespace、call_id 相关错误。此场景覆盖基础往返；只有客户端实际发送 additional_tools 时才覆盖增量声明。
2. **客户端搜索工具**：有可用插件/MCP 且客户端启用工具搜索时，要求执行一个具体的只读插件任务，例如查找一份已知文档。应先搜索、加载匹配工具，再调用工具并读回结果。客户端若直接发送全部工具，就不会触发搜索；开口说“搜索工具”不能替代实际协议声明。服务端托管 tool_search 不支持。
3. **多轮推理与回复**：让它分析一个需要多步修改的程序问题，再追加纠正要求。应能显示已有思考、执行工具并完成回答，下一轮不因 reasoning 历史报错。界面是否显示由客户端控制；上游没提供签名或 phase 时，此场景不验证这两个字段。

## 哪些分支必须看协议，不能靠提示词保证

| 功能 | 确切触发条件 | 预期结果 |
|---|---|---|
| allowed_tools | 请求 tool_choice 为 allowed_tools | 只把选中的工具交给上游，拒绝上游返回其他工具 |
| 延迟加载 | 声明 client tool_search 和 defer_loading；回传 completed tool_search_output | 搜索前不可调用；结果中的工具从该位置起可用 |
| 工具撤销 | developer 消息完整匹配 Codex 固定撤销模板 | 从下一次可用列表删除，保留历史调用身份；后续 additional_tools 可恢复 |
| phase | 输入 assistant 消息或上游 delta/message 实际带 commentary/final_answer | 保留显式值，不把不同阶段合并，不凭文本猜测阶段 |
| 签名回放 | 上游 thinking.content 和非空 thinking.signature | reasoning item 带网关载体，下一轮原样回传可恢复 thinking 对象 |
| 拒绝 / 过滤 | 上游实际返回 refusal / finish_reason:content_filter | refusal 块或 incomplete；不把未完成工具调用当成可执行结果 |

签名载体使用 `encrypted_content` 作为兼容传输字段，内容是带版本前缀的 JSON，**不是加密**；只保存真实上游签名，不验证或伪造签名。无法解密 OpenAI 的原生 encrypted_content。跨模型载体明确拒绝。截断、过滤的结果不输出可复用签名。上游只返回 reasoning_content 时仍走明文回放。

`phase` 转为 chat 消息扩展字段，保留其边界；CodeAgent 是否采用该扩展仍需实机确认。如果上游不返回 phase，网关也不会补出“原生阶段”。工具撤销仅识别 Codex 默认完整英文模板，不解释用户消息、工具输出或任意自然语言；客户端定制模板仍保留为指令文本。

## PowerShell：确定触发工具选择和撤销

这组请求只定义一个不执行的演示工具，不会操作文件；它验证请求转换和上游交互。第二个请求用本地校验明确验证撤销，不依赖模型是否听话。

```powershell
$base = 'http://127.0.0.1:8787'
$model = 'GLM-5.3-Auto(Volcano-MaaS)' # 改成 /v1/models 中的真实 ID
$tool = @{type='function'; name='probe'; description='Return the supplied value'; parameters=@{type='object'; properties=@{value=@{type='string'}}; required=@('value')}}
$body = @{model=$model; store=$false; stream=$false; input='Call probe with value hello'; tools=@($tool); tool_choice=@{type='allowed_tools'; mode='required'; tools=@(@{type='function'; name='probe'})}}
$json = $body | ConvertTo-Json -Depth 30
$r = Invoke-RestMethod "$base/v1/responses" -Method Post -ContentType 'application/json' -Body ([Text.Encoding]::UTF8.GetBytes($json))
$r.output | ConvertTo-Json -Depth 30
# 预期 function_call，name=probe，arguments 为合法 JSON。

$body.input = @(@{role='developer'; content="The following tools are no longer available. Do not call them:`n- probe"}, @{role='user'; content='hello'})
# 保留强制选择 probe，验证撤销后不能强制调用它。
$json = $body | ConvertTo-Json -Depth 30
try {
  Invoke-RestMethod "$base/v1/responses" -Method Post -ContentType 'application/json' -Body ([Text.Encoding]::UTF8.GetBytes($json))
} catch { $_.ErrorDetails.Message }
# 预期 HTTP 400：tool_choice references an unavailable tool；不是上游随机选择。

# 在撤销之后重新声明，应恢复可用。
$body.input = @($body.input[0], @{type='additional_tools'; role='developer'; tools=@($tool)}, @{role='user'; content='Call probe with value restored'})
$json = $body | ConvertTo-Json -Depth 30
Invoke-RestMethod "$base/v1/responses" -Method Post -ContentType 'application/json' -Body ([Text.Encoding]::UTF8.GetBytes($json)) | ConvertTo-Json -Depth 30
```

若失败，提供客户端版本、模型 ID、网关请求 ID、状态码及错误正文即可。不要分享密钥、签名载体或业务提示全文。本地模拟已覆盖阶段切换、签名分片及回放、撤销后恢复、搜索后撤销、跨模型和混合推理拒绝；模拟不能替代真实上游行为验收。

实现参考：[LiteLLM reasoning_items](https://github.com/BerriAI/litellm/blob/main/litellm/responses/litellm_completion_transformation/reasoning_items.py)、[Codex 工具撤销通知](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/src/context/world_state/top_level_tools.rs)。未引入新运行依赖。

## 补充：phase、agent 消息、配置更新与旧 shell

这四项仅在请求实际携带相应项目时触发；普通终端工具仍沿用 function_call，无需更改 Codex 的 shell_type。

- `partial_answer`：与 commentary/final_answer 一样接受并保留，输入阶段边界和上游输出阶段均支持；没有阶段时不推断。
- `agent_message`：支持顶层明文项目。Chat 没有原生 agent-message 角色，因此转换为明确标注来源的 user 角色数据消息，JSON 中保留 author、recipient 和原始文本块。它不会被提升为 system/developer 指令；这属于文本适配，不是原生多 agent 身份隔离。加密内容仍拒绝。
- `configuration_update`：只接受 reasoning.effort。按 input 顺序取最后一次更新，覆盖请求级 effort（Codex 可能固定旧请求档位以复用缓存）；summary/context 保留。控制项不作为对话文本发给模型。不自动开启目录的 supports_reasoning_effort_updates，因为目前目录没有经过上游验证的可选档位；已经发送该项目的客户端可直接使用。
- `local_shell`：tools 中声明 `{"type":"local_shell"}` 后，桥接为上游函数。上游参数完整校验通过后输出 local_shell_call，由客户端执行；网关不执行命令。支持强制选择和 allowed_tools。历史中的 completed local_shell_call 与 function_call_output 按 call_id 配对，也接受旧 local_shell_call_output 的 id。command 必须为 argv 数组；保留 timeout_ms、working_directory、env、user。不完整、缺少结果或加密调用明确拒绝。

### 请本地 agent 运行的最小回归

以下每组作为独立请求的 `input`，外层加真实 `model` 和 `store:false`，POST `/v1/responses`。这些请求只提供历史，不要求实际执行命令。预期均通过解析并进入上游，而不是 parse_request 阶段 400；上游业务错误需另行分析。

阶段：
```json
[
  {"type":"message","role":"assistant","phase":"partial_answer","content":"目前已确认第一步。"},
  {"type":"message","role":"user","content":"请简短回复收到。"}
]
```

子 agent 消息：
```json
[
  {"type":"agent_message","author":"subagent","recipient":"root","content":[{"type":"input_text","text":"已检查文件，无需修改。"}]},
  {"type":"message","role":"user","content":"请复述子 agent 的结论。"}
]
```

配置更新（外层可同时放 `"reasoning":{"effort":"high"}`，检查实际生效的是 none）：
```json
[
  {"type":"configuration_update","reasoning":{"effort":"low"}},
  {"type":"configuration_update","reasoning":{"effort":"none"}},
  {"type":"message","role":"user","content":"请简短回复收到。"}
]
```

旧 shell 历史与结果：
```json
[
  {"type":"local_shell_call","call_id":"call_shell_1","status":"completed","action":{"type":"exec","command":["echo","hello"]}},
  {"type":"function_call_output","call_id":"call_shell_1","output":"hello"},
  {"type":"message","role":"user","content":"刚才命令输出是什么？"}
]
```

shell 生成路径可另外用 `tools:[{"type":"local_shell"}]`、`tool_choice:{"type":"local_shell"}`，要求生成 `echo hello` 的调用。预期 output 中为带 action 的 local_shell_call，而不是内部桥接函数名；只有真实客户端执行并回传结果才算完整实机验收。用 HTTP 探测不会执行该命令。

来源：Codex [消息结构与 shell action](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/protocol/src/models.rs)、[配置更新与固定请求档位](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/src/session/reasoning_effort.rs)、[shell 结果配对](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/src/tools/executed_tool_calls.rs)。

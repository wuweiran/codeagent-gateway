# codeagent-gateway

面向华为内部 CodeAgent 模型服务的轻量 API 网关，提供 OpenAI Chat Completions、Responses 和 Anthropic Messages 接口。内置 W3 登录、模型目录查询和协议转换，工具执行、文件访问与任务循环由客户端负责。

运行需要可访问 CodeAgent 服务的公司网络环境。Windows 发行包包含独立 exe，无需安装 Python 或 Rust。

## 安装与启动

从 GitHub Releases 下载对应版本的 Windows x64 ZIP，解压后双击 `codeagent-gateway.exe` 即可启动。无参数运行默认执行 `start`；Windows 下使用 exe 同目录的配置和登录缓存，启动失败时按回车关闭窗口。

也可以在 PowerShell 中运行：

```powershell
.\codeagent-gateway.exe start
```

查看全部命令、参数和使用示例：

```powershell
.\codeagent-gateway.exe --help
```

`-h` 或 `help` 也可查看帮助。查看某个命令的详细用法：

```powershell
.\codeagent-gateway.exe help start
.\codeagent-gateway.exe login --help
```

`start` 无需配置文件即可运行：使用内置默认值，复用或刷新登录会话，获取模型目录，然后监听 `127.0.0.1:8787`。首次登录输入 W3 账号。密码隐藏输入，不保存。只有在密码提示处直接回车才会打开浏览器进行 OAuth 授权。如果账号需要 MFA，请选择浏览器登录。当前版本不支持在终端提交验证码，密码登录遇到 MFA 时会提示并停止，不会自动打开浏览器或覆盖已有会话。

启动后，终端显示可用模型的真实 ID、token 上限和客户端地址。保持终端运行，按 Ctrl+C 停止。

从源码构建需要 Rust 工具链：

```sh
cargo build --locked --release
```

产物位于 `target/release/`。Linux 构建需要系统 OpenSSL 开发库；Windows 使用系统 TLS，并静态链接 C 运行库。已有 `gateway.json` 和登录缓存仍可读取，可将 exe 放在原目录运行。

常用命令：

| 命令 | 用途 |
| --- | --- |
| `--help` / `help` | 查看命令、参数和使用示例；`help start` 查看启动参数 |
| `start` | 登录并启动服务 |
| `init` | 按需生成 `gateway.toml`，不覆盖已有配置 |
| `login` | 重新登录 |
| `models` | 查询并显示模型目录 |
| `serve` | 使用已有配置和会话启动服务 |

需要自定义参数时，可以直接通过命令行覆盖：

```powershell
.\codeagent-gateway.exe start --port 9000 --max-concurrent 4
```

### 终端 MFA 交互

当前终端交互仅供离线测试。在源码目录运行 `cargo run --locked --example mfa_terminal`。仅使用示例显示的测试码，不要输入真实验证码。输入以星号显示，按退格修改，输入 6 位数字后按回车提交一次。Esc 或 Ctrl+C 取消，5 分钟后超时。该示例不会联网、登录账号或修改会话，也不随网关发行。

## 客户端配置

客户端使用目录中的真实模型 ID。网关不提供模型别名或未知模型兜底。本地 API key 可填写 `local`，也可省略；W3 认证由网关管理。

| 客户端协议 | Base URL | 推理端点 |
| --- | --- | --- |
| OpenAI Chat Completions | `http://127.0.0.1:8787/v1` | `/v1/chat/completions` |
| OpenAI Responses / Codex | `http://127.0.0.1:8787/v1` | `/v1/responses` |
| Anthropic Messages / Claude Code | `http://127.0.0.1:8787` | `/v1/messages` |

### Claude Code

编辑用户级配置 `~/.claude/settings.json`（Windows：`%USERPROFILE%\.claude\settings.json`），将下面内容合并到已有配置中：

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8787",
    "ANTHROPIC_AUTH_TOKEN": "local",
    "ANTHROPIC_MODEL": "<模型 ID>"
  }
}
```

将 `<模型 ID>` 替换为启动日志或 `models` 命令列出的值。保留已有设置和 `env` 中的其他键，保存后重启 Claude Code；使用 VS Code 扩展时重新加载扩展窗口。只对某个项目生效时，可写入项目的 `.claude/settings.local.json`。

### Codex

`GET /codex/models` 提供 Codex 模型元数据，`input_modalities` 根据PromptCenter 的 `supports_images` 生成，支持文本和图像；缺失或无效时按文本处理。`/v1/models` 不返回模态扩展字段。Codex 通过 `model_catalog_url` 直接读取网关提供的模型目录。

在 `%USERPROFILE%\.codex\config.toml` 中配置：

```toml
model = "<模型 ID>"
model_provider = "codeagent"
web_search = "disabled"

[model_providers.codeagent]
name = "CodeAgent Gateway"
base_url = "http://127.0.0.1:8787/v1"
model_catalog_url = "http://127.0.0.1:8787/codex/models"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
```

将 `<模型 ID>` 替换为网关列出的真实模型 ID。`model_catalog_url` 放在 `[model_providers.codeagent]` 表内，顶层配置放在该表之前；已有 provider 表时合并配置，避免重复定义。先启动网关，再启动或重启 Codex。

`web_search = "disabled"` 关闭需要服务端执行的原生搜索。客户端通过普通工具提供的浏览器、搜索或 Computer Use 能力走工具调用链路；截图理解仍要求模型支持图片输入。

## 配置

配置优先级为 **命令行 > 配置文件 > 内置默认值**。普通启动不会创建配置文件；需要持久化设置时，运行 `codeagent-gateway init` 生成可选的 `gateway.toml`，或参考 [配置示例](examples/gateway.example.toml)。

默认在当前目录查找 `gateway.toml`，没有时兼容读取 `gateway.json`；两者都存在时只读取 TOML。Windows 无参数启动（双击）在 exe 同目录查找。使用 `--config C:\path\gateway.toml` 可指定文件；显式指定的文件不存在或格式错误时会报错。

```toml
port = 9000
max_concurrent = 4
```

常用选项支持放在子命令前后，不会写回配置文件：

| TOML 字段 | 命令行选项 | 默认值 | 含义 |
| --- | --- | --- | --- |
| `region` | `--region` | `"auto"` | 自动选择服务区域，也可指定 `yellow` / `green` |
| `port` | `--port` | `8787` | 本地监听端口 |
| `timeout` | `--timeout` | `120` | 单次网络操作超时，秒 |
| `request_timeout` | `--request-timeout` | `600` | 整个推理请求时限，包含流式输出，秒 |
| `max_concurrent` | `--max-concurrent` | `3` | 同时处理的推理请求数，超限返回 429 |
| `max_output_tokens` | `--max-output-tokens` | 未设置 | 客户端未指定时的输出长度；Messages / Responses 再回退到模型目录上限，缺失时由上游决定 |
| `environment_proxy` | `--environment-proxy` | `false` | 使用环境代理；`--environment-proxy=false` 可覆盖文件中的 `true` |
| `ca_file` | `--ca-file` | 未设置 | 自定义 CA 的 PEM 文件路径 |

网关仅监听本机回环地址，不校验本地客户端 key。登录会话 `session.json` 和模型目录缓存 `catalog-cache.json` 保存在选中配置文件旁；未使用配置文件时保存在默认查找目录。它们由网关维护，无需手动配置。Windows 会话使用当前用户 DPAPI 保护，其他系统以 0600 权限保存。登录会话由启动时加载的网关进程管理。

### 会话续期

- 网关在启动、发送请求前和服务运行期间每 60 秒检查有效期。带刷新凭据的会话在剩余时间不足 5 分钟时尝试续期。当前密码登录没有刷新凭据，可用到实际过期。
- 同一网关进程中的并发请求共享刷新结果。单次刷新最多等待 10 秒。遇到临时故障时，30 秒内不重复刷新，原访问凭据仍有效时继续使用。已过期则返回错误，保留磁盘会话。
- 模型目录或推理请求收到 HTTP 401 时，网关优先复用并发请求更新后的凭据，否则尝试刷新。仅在获得不同的有效访问凭据后重发一次。资源接口返回 403 时直接报告权限错误。
- 刷新接口返回 401 或 403 时，该进程停止使用被拒绝的刷新凭据。若提示重新登录，请停止网关，执行 `login` 后重新启动。

## 模型目录与推理参数

| 端点 | 用途 |
| --- | --- |
| `GET /health` | 检查网关是否运行，不检查上游 |
| `GET /v1/models` | 模型 ID 及上下文、输入、输出上限 |
| `GET /codex/models` | Codex 模型目录、基础指令和能力元数据 |

网关仅从 PromptCenter 获取模型目录。默认使用内置服务地址，从 `/v1/agent-center/agents/useragents` 查找 `agents[].alias.alias_en_us` 为 `CodeAgentCLI` 的 Agent，缓存 ID 五分钟，再查询 `/v1/agent-center/agents/detail`。网关读取 `gpts.models`，跳过明确禁用或隐藏的条目。

如果未能自动发现 Agent，或同名 Agent 有多个，可在 `gateway.toml` 中指定当前账号的 Agent ID 以跳过列表查询。只有需要更换服务地址时才配置 `promptcenter_base`，请确保它是可信的公司内网 HTTPS 地址，网关会向该地址发送认证请求头。

```toml
[w3]
agent_id = "<当前账号的 CodeAgentCLI Agent ID>"
# promptcenter_base = "https://example.invalid/PromptCenterService"
```

客户端用 `model_alias` 选模。两个目录 API 的 `display_name` 优先使用 `model_name`，缺失时使用 ID。终端只显示模型 ID 和能力信息。网关将 `model_parameters` 下的 `context_window`、`input_length`、`max_tokens` 分别作为上下文、输入和输出上限。Auto 沿用静态路由，不调用分类器，也不单独查询隐藏子模型的参数。

网关从 `custom_config.model_param` 读取 `temperature`、`top_p`、`top_k`、`tool_stream` 默认值，客户端显式设置优先。若 `custom_config.enable_thinking` 是布尔值，则强制使用该值，目标模型的显式设置优先于入口模型。

缺失的上限保持未知。Messages / Responses 未指定输出预算时，依次使用网关显式配置、目录报告的输出上限；Auto 入口与目标都报告上限时取较小值，均缺失时由上游决定。网关不自动裁剪历史；客户端也未必读取 `/v1/models` 的扩展字段。

推理请求按五分钟间隔触发目录刷新，模型列表查询主动刷新。临时网络故障或可重试 HTTP 错误时，可使用同账号、同环境、同区域且不超过一天的缓存；认证和权限错误直接报告。

Codex 目录保留上游的 `context_window`，并按最大输入 token 数的 90%（向下取整）计算 `auto_compact_token_limit`。仅当该阈值早于 Codex 默认的上下文窗口 90% 时返回；相等或更晚则省略。上游只报告输入上限时也提供该阈值，未报告输入上限时不提供。

推理地址由服务区域决定。Auto 模型按 large → medium → small 选择有效目标，排除 classifier。生成参数按入口模型默认值 → 目标模型默认值 → 客户端请求合并。

### 思考控制

- Chat Completions 保留客户端的 `reasoning_effort` 和思考设置，未指定时使用模型默认值。
- Messages 的 `thinking` 控制开关，`output_config.effort` 转为 `reasoning_effort`；省略 `thinking` 时默认关闭。
- Responses 的 `reasoning.effort` 转为 `reasoning_effort` 与思考开关；未指定时默认关闭。
- 以上三个接口均遵循目录中显式指定的 `custom_config.enable_thinking` 布尔值。

Codex 目录只发布上游明确提供的思考默认值和可映射选项。只有 `enable_thinking: true`、没有明确 effort 时，`supported_reasoning_levels` 可以为空；单个默认值不能证明模型支持完整的低、中、高档位。参数被上游接受也不保证每个模型执行相同的强度语义。

## API 支持范围

Chat Completions 使用独立透传通道；Messages 和 Responses 将请求转换为上游 Chat Completions，再适配返回协议。模型是否支持视觉、结构化输出及具体生成参数，取决于上游。

### Chat Completions

保留消息角色、工具定义与结果、生成参数、多模态内容块及扩展字段；返回原始响应信息、多个 choices、推理文本、usage 和流式增量。上游流式与请求设置不一致时，在 JSON 与 SSE 之间转换。

附件内容直接传递，网关不下载或转换附件；文件 ID 需要上游能够识别。支持创建推理请求，不提供 completion 存储、查询、修改和删除，`store:true` 明确拒绝。

### Messages

支持流式和非流式文本、多轮工具调用、工具选择与并行控制，以及 URL/base64 图片输入。工具结果中的图片转换为后续用户消息。JSON Schema 输出转换为上游 `response_format`，约束效果由模型决定。

思考文本转换为 thinking 块，真实上游签名保留并可回传。`thinking.display` 的 `summarized` / `updates` 返回已有思考文本，`omitted` 隐藏文本；不会额外生成摘要。`budget_tokens` 和 adaptive 不构成上游的硬预算控制。加密 `redacted_thinking` 不支持。

支持客户端明确请求的 `clear_thinking_20251015` 和 `clear_tool_uses_20250919` 上下文编辑；自动摘要与压缩由客户端负责。完整 deferred 工具定义按提前加载处理，缓存提示不保证产生缓存效果。服务端工具、PDF 和文件 ID 尚不支持。

`POST /v1/messages/count_tokens` 提供本地文本粗估：按转换后 JSON 的 UTF-8 字节数折算并加消息开销，包含系统指令、工具定义和调用历史。它不是模型 tokenizer，不用于替换推理返回的实际 usage，图片计数明确拒绝。

### Responses

支持以下客户端链路：

- 文本与图片 URL/data URI、函数工具、多轮结果回传、并行调用和工具选择。
- custom 工具、namespace、`additional_tools` 增量声明及 Codex 工具撤销通知；custom grammar 作为工具说明传递。
- 客户端执行的 `tool_search`、延迟工具发现，以及 `local_shell_call` 与 `function_call_output` 配对。命令由客户端执行。
- 明文 reasoning 历史、`agent_message` 来源标记、`configuration_update.reasoning.effort`，以及显式的 commentary / partial_answer / final_answer 阶段。
- JSON / JSON Schema 输出、refusal 内容块、截断和内容过滤的 incomplete 状态。

上游思考文本通过 reasoning summary 事件返回。真实签名使用版本化 JSON 载体放入 `encrypted_content`，用于同模型回传；该载体不是加密内容，也不兼容 OpenAI 原生加密推理。`reasoning.context`、summary 风格和 `text.verbosity` 不保证具有原生控制效果。

接口为无状态模式：客户端每次提供所需历史，使用 `store:false`。当前不支持 `previous_response_id`、服务端会话、后台响应、远程压缩、WebSocket、音频/文件 ID 输入及服务端托管工具。原生 `computer_call` 不支持；通过 function/custom 提供的客户端 Computer Use 可使用现有工具链路。

## 连接与错误处理

直连推理使用 HTTP/1.1 连接池。客户端断开连接或请求超过总时限时，网关停止交付并关闭已建立的上游连接；是否停止模型计算由上游决定。流式空闲时发送 SSE 注释心跳，不生成额外 token。

推理请求最多发送三次，包含 401 恢复后的重发。HTTP 429/500/502/503/504 遵循 `Retry-After` 退避重试。网络超时、其他 4xx、已开始的响应流不重试。网关不自动切换模型。`need-switch-model` 会停止本层重试。服务端排队协议未启用。

流式工具参数校验完成、上游正常结束后才发送成功完成事件；无效参数、断流或工具截断明确报错。客户端应等待完整的成功结束状态后执行工具。

请求体上限为 8 MiB，包含 base64 编码后的体积。上游未提供 usage 时，不用本地估算伪装实际用量。

## 排障

```powershell
.\codeagent-gateway.exe start --debug
```

每次密码登录都使用独立的 HTTP 客户端，登录 Cookie 不会带入下次登录或推理请求。认证失败时，终端只报告失败阶段、适用的 HTTP 状态码或本地错误说明，不输出认证响应正文。

正常日志显示请求、耗时和错误；调试模式补充连接阶段与模型路由。推理 HTTP 错误打印上游原始正文，最多 64 KiB，终端控制字符转义显示，不写 dump 文件。网关不主动打印请求正文或认证头，但上游错误正文可能包含其回显的请求内容。

发送上游前，若序列化请求体超过 4 MiB，网关会按消息历史顺序，从最旧图片开始逐个替换为空文本，直到请求体不超过 4 MiB，尽量保留最近的图片。同一消息内按图片出现顺序处理，并输出一行 warning，记录清空的图片数量及处理前后的字节数。客户端历史不变；全部图片清空后若仍超限，上游仍可能返回 413。

| 现象 | 检查方法 |
| --- | --- |
| 客户端连接失败，网关没有收到请求 | 检查 base URL、端口和客户端代理；将 `127.0.0.1,localhost` 加入客户端的 `NO_PROXY` |
| 未找到模型 | 用 `models` 查询真实 ID，检查客户端配置及会话选中的模型 |
| Codex 模型列表为空 | 确认网关已启动，检查 provider 内的 `model_catalog_url` 和 `/codex/models` 返回内容，再重启客户端 |
| HTTP 400 | 查看上游原始错误中的参数名和原因 |
| HTTP 401 | 检查会话是否有效，必要时重新登录 |
| HTTP 403 | 检查账号对模型或目录的访问权限 |
| 超时 | 区分网络操作超时与请求总时限，再检查网络、代理和上游状态 |

## 构建、测试与发布

```sh
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked --all-targets
cargo build --locked --release
```

Rust 合约测试使用 Python 版本的固定请求和 SSE 事件样例。`tests/reference/` 是冻结的 Python 测试参考实现，仅供回归验证，不参与编译或发行。HTTP 测试使用本机 TLS 模拟上游，无需连接公司服务；通过 `CODEAGENT_GATEWAY_BIN` 指定 Rust 可执行文件后运行 `python -m unittest discover -s tests -v`。测试夹具中的证书与私钥只用于本机模拟服务。

普通分支提交和 PR 运行 Windows / Linux 构建与测试，保留 14 天测试用可执行文件（Actions → 对应运行 → Artifacts），不创建 Release。正式发布按需执行：

1. 修改 `Cargo.toml` 的版本号，并更新、提交 `Cargo.lock`。
2. 在验证通过的提交上创建对应 tag，例如 `v0.2.0`，再推送该 tag。
3. 发布工作流检查 tag 与程序版本一致，运行测试、构建 Windows x64 / Linux x64 ZIP，上传到同名 GitHub Release，并附 SHA-256 校验文件。

同一版本号只发布一次；后续修复使用新版本号。`codeagent-gateway --version` 显示程序版本。

## 第三方许可

Codex 模型目录附带的基础指令改编自固定版本的 Codex 源码，来源及修改说明见 [CODEX_NOTICE](assets/CODEX_NOTICE)，许可见 [CODEX_LICENSE](assets/CODEX_LICENSE)。

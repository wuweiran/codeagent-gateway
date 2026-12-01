# codeagent-gateway

面向华为内部 CodeAgent 模型服务的独立、轻量 API 网关。Python 3.11+，运行时只使用标准库；不依赖 Umeko，也不包含 Agent Runtime 或 GUI。工具执行、文件访问和任务循环由客户端负责。

## 当前状态

首个可联调版本：提供文本、流式响应、函数工具调用及工具结果回传。支持 W3 浏览器登录流程和已有 OpenAI-compatible 服务两种上游。

**本地模拟测试通过不代表公司内网或 Codex / Claude Code 已经验收。** W3 登录根据 Provider 0.1.9 源码独立实现，仍需在内网验证。当前为三种协议的文本/工具子集，不承诺完整客户端兼容。

| API | 请求路径 | 客户端 base URL 通常填写 |
| --- | --- | --- |
| Chat Completions | `/v1/chat/completions` | `http://127.0.0.1:8787/v1` |
| Anthropic Messages | `/v1/messages` | `http://127.0.0.1:8787` |
| Responses | `/v1/responses` | `http://127.0.0.1:8787/v1` |

这三个标准请求路径都有 `/v1`；SDK 是否自动补上 `/v1` 不同，因此不能给所有客户端机械填写同一个 base URL。Messages 支持 `?beta=true` 等查询字符串。

## Windows 上运行

安装 Python 3.11+，下载本仓库并进入目录。以下命令在 PowerShell 中逐行执行；不需要行末续行符。在源码目录可直接运行，无需安装 Python 依赖。

### 方式一：W3 / CodeAgent

把已有 Provider ZIP 放在当前目录，然后执行：

```powershell
python -m codeagent_gateway init --provider-zip .\w3-codeagent-provider-0.1.9.zip --region yellow
python -m codeagent_gateway login
python -m codeagent_gateway models
```

- `yellow` 仅为区域示例，请使用此前成功配置的区域。也可选择 ZIP 中的其他区域；暂不自动探测。
- `init` 只读取 ZIP 的连接配置，不执行插件代码；已有配置不会覆盖。
- `login` 提示输入 W3 账号，打开系统浏览器完成登录/MFA，验证用户信息后保存会话；不要求填写或保存密码。
- `models` 查询上游目录，返回真实模型 ID。不要从模型显示名称猜 ID。

打开生成的 `gateway.json`，把 `models` 改为真实 ID 对照，例如：

```json
"models": {
  "codeagent": "这里填写 models 命令返回的真实 ID"
}
```

保存后启动：

```powershell
python -m codeagent_gateway serve
```

保持此终端运行，客户端模型填 `codeagent`，API key 填配置里自动生成的 `gateway_key`。停止用 Ctrl+C。配置变更后重启服务。

### 方式二：已有 OpenAI-compatible 内网服务

```powershell
python -m codeagent_gateway init
```

编辑 `gateway.json` 的 `base_url` 为服务提供的实际地址（通常以 `/v1` 结尾），再在 PowerShell 中设置上游密钥：

```powershell
$env:CODEAGENT_UPSTREAM_KEY = Read-Host '输入上游 API key'
python -m codeagent_gateway models
```

第一行回车后会等待输入密钥；输入并回车，再执行下一行。密钥仅设置在当前终端环境中，不是网关提供给客户端的 `gateway_key`。填写模型映射后执行 `serve`。此模式不执行 W3 登录。

可选安装方式为 `python -m pip install .`，之后可用 `codeagent-gateway` 代替 `python -m codeagent_gateway`。指定其他配置文件时，全局参数放在子命令前：`python -m codeagent_gateway --config C:\path\gateway.json serve`。

## 能力和边界

- 三种 API 都支持流式和非流式文本；工具参数收完整并验证为 JSON 对象后再返回。文本仍然逐段传输。
- 支持 function tools、多工具调用历史和结果回传。Responses custom tools 通过 `{ "input": "..." }` 函数参数转换；不实现其 grammar 约束，不保证模型能够正确生成补丁。
- Responses 当前无状态；每次发送完整历史，使用 `store:false`。不支持 `previous_response_id`、会话存储、后台任务、压缩端点或 WebSocket。
- 暂不支持图片、thinking/reasoning 内容、Computer Use 和服务端内置工具。W3 推理请求关闭 `enable_thinking`；需要扩展推理的客户端配置尚不能直接使用。
- 不支持 Messages token-counting 端点，也尚未验证 Claude Code 的额外请求、自动压缩和全部 beta 功能。
- 尚未支持结构化输出保证；不能把标准协议子集等同于 OpenAI/Anthropic 原生模型能力。
- 上游断流、无正常结束标记、未知工具、无效工具参数会显式报错。输出长度截断时不返回可能不完整的工具调用。
- token 用量来自上游；上游不提供时返回 0，不代表实际免费或无消耗。停止序列命中信息尚未完整映射。
- 客户端断开后，正在阻塞的上游读取可能持续到超时；暂未实现主动中止/心跳。`timeout` 是网络操作超时，不是任务总时限。

## 配置与诊断

默认只监听 `127.0.0.1:8787`，请求需要 `gateway_key`，支持 Bearer 或 `x-api-key`。不提供公网部署模式。

- `GET /health`：网关是否启动，不检查上游。
- `GET /v1/models`：客户端可用的已配置别名，需要网关密钥。
- `models` 命令：真正查询上游目录；目录成功不代表推理权限也成功。
- `max_concurrent` 默认 3，超限返回 429；不假定上游账号一定有 3 并发权限。
- `max_output_tokens` 默认 4096，可按模型限制调整。
- 默认不使用环境代理。确需代理时设置 `environment_proxy: true`；内部 CA 可通过 `ca_file` 指定 PEM 证书文件，不关闭 TLS 校验。
- 日志仅包含路由、耗时和错误类别，不打印请求正文或密钥。HTTP 401/403 检查认证和权限，404 检查模型/路径，502 检查网络、证书或上游协议。

会话保存在配置旁的 `session.json`。Windows 使用当前用户 DPAPI；其他系统以权限 0600 保存，**不是加密存储**。请勿提交配置、会话或密钥。W3 会话临近过期时自动刷新；刷新失败需重新 `login`，暂不在 401 后自动重放推理请求。删除会话文件并重启可清除本地登录，但不撤销服务端令牌。

## 验证与下一步

```powershell
python -m unittest discover -s tests -v
```

测试使用本机模拟 HTTP 上游和模拟 W3 响应，不访问公司服务。CI 配置覆盖 Windows/Linux 和 Python 3.11/3.13；以实际 Actions 运行结果为准。

内网验收顺序：登录 → 模型目录 → 简单文本 → 流式文本 → 工具调用/回传 → 目标客户端多步文件任务。先保存脱敏请求形状和错误类别，再补齐客户端实际需要的协议差异；不要以一次聊天成功判断 Agent 兼容。

W3 登录沿用 Provider 的授权、轮询、用户验证和刷新端点；构造授权 URL 时补齐了原 ZIP 字符串中缺少的 `?`，明确选区避免其自动选区路径问题。上述修正是否符合实际内网服务，仍需现场确认。仓库代码不包含公司域名、账号、模型 ID 或密钥。

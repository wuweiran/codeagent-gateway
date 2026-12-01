# codeagent-gateway

面向华为内部 CodeAgent 模型服务的独立、轻量 API 网关。Python 3.11+，运行时只使用标准库；不依赖 Umeko，也不包含 Agent Runtime 或 GUI。工具执行、文件访问和任务循环由客户端负责。

## 当前状态

首个可联调版本：提供文本、流式响应、函数工具调用及工具结果回传。仅接入 CodeAgent，内置 W3 登录、模型目录与推理连接配置。

**本地模拟测试通过不代表公司内网或 Codex / Claude Code 已经验收。** W3 登录根据 Provider 0.1.9 源码独立实现，仍需在内网验证。当前为三种协议的文本/工具子集，不承诺完整客户端兼容。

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
python -m codeagent_gateway init
python -m codeagent_gateway login
python -m codeagent_gateway serve
```

- 默认自动选择服务，无需了解区域。首次推理前依次验证服务的模型目录，单个候选网络操作超时为 5 秒；成功结果在当前进程内缓存，失败明确报错，不盲目回退。目录探测通过仍不代表实际推理权限通过。
- 仅排障时使用 `init --region yellow` 或 `green`。已有配置不会自动修改；此前生成的配置可将 `"region"` 改为 `"auto"`，旧版 `w3.inference_base` 覆盖项需一并删除。
- `init` 创建本地配置；已有配置不会覆盖。W3 接入逻辑和服务地址已纳入代码，不加载外部 Provider。
- `login` 提示输入 W3 账号，打开系统浏览器完成登录/MFA，验证用户信息后保存会话；不要求填写或保存密码。
- 登录后自动获取并显示账号可用的真实模型 ID，不要求选择默认模型，也不写入模型映射。
- `serve` 自动获取模型目录，客户端通过 `/v1/models` 获取并选择真实模型，不需要编辑网关 JSON。若客户端不支持模型列表，需要在客户端填写真实模型 ID。
- 客户端 API key 使用 `gateway.json` 中自动生成的 `gateway_key`。
- 单独查看或刷新模型目录可执行 `python -m codeagent_gateway models`。登录已成功但目录查询失败时，可通过该命令重试，不必重新登录。

保持 `serve` 终端运行，停止用 Ctrl+C。不提供别名设置或 CLI 默认模型选择。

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
- `GET /v1/models`：查询上游并返回真实模型，需要网关密钥。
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

W3 登录沿用 Provider 的授权、轮询、用户验证和刷新端点；构造授权 URL 时补齐了原 ZIP 字符串中缺少的 `?`，将自动探测与认证请求头生成解耦，避免原代码的递归调用。上述修正是否符合实际内网服务，仍需现场确认。此私人仓库内置原 Provider 的服务地址及 OAuth 客户端标识，不包含用户账号、模型 ID 或密钥。原 ZIP 仅作为开发参考，不是安装或运行依赖。

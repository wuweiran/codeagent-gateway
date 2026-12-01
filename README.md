# codeagent-gateway

面向华为内部 CodeAgent 模型服务的独立、轻量 API 网关。

## 项目目标

计划提供三种兼容 API，让现有 Agent 客户端使用内部模型：

- OpenAI Chat Completions：`POST /v1/chat/completions`
- Anthropic Messages：`POST /v1/messages`
- OpenAI Responses：`POST /v1/responses`

主要目标客户端为 Codex，同时兼顾 Claude Code 和其他兼容客户端。
网关负责认证、模型请求和协议转换；工具执行与 Agent 任务循环由客户端负责。

## 设计原则

- 独立于 Umeko Desktop、其 Agent Runtime 和聊天界面。
- 优先保证文本代码任务、流式响应及多轮工具调用的正确性。
- 面向 Windows 公司电脑，简化配置、启动和诊断。
- 分离在线模拟测试与公司内网真实服务验收。
- 凭据和真实业务数据不提交到仓库。

## 当前状态

项目处于需求分析与架构设计阶段，尚未实现上述 API，也尚未确认技术栈。
现有 Provider 的接入经验将作为参考，客户端兼容性以实际测试结果为准。

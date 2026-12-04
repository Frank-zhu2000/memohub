# llm-proxy Specification

## Purpose

定义 MemoHub 零代码透明代理薄壳（`LLM Proxy`）能力，面向 OpenAI `/v1/chat/completions` 与 Anthropic `/v1/messages` 客户端提供 SSE 分块实时透传、有界前置记忆注入、回合后异步抽取抓取、100% Fail-Open 容错、服务端上游白名单防 SSRF 与凭据零落盘隔离。

## Requirements

### Requirement: OpenAI 与 Anthropic 透明转发及 SSE 分块零缓冲透传
代理薄壳 SHALL 暴露 `GET /health`、`POST /v1/chat/completions` 与 `POST /v1/messages`。非流式请求返回上游完整状态码与响应体；`stream=true` 请求 MUST 逐块实时透传 SSE 帧而不缓冲整段响应，不得破坏多模态块与 `tools`/`tool_calls` 字段。

#### Scenario: OpenAI 与 Anthropic 流式请求实时分块透传
- **WHEN** 客户端携带 `stream=true` 分别请求 `POST /v1/chat/completions` 与 `POST /v1/messages`
- **THEN** 代理 MUST 在上游首个 SSE 分块到达时即刻向下游输出，完整透传所有上游事件块且不改动原消息中的 `tools` 或多模态内容块

#### Scenario: 畸形请求体或非 JSON 载荷返回 422
- **WHEN** 客户端向代理转发端点发送非法 JSON 或缺少 `messages` 字段的请求体
- **THEN** 代理 MUST 返回 HTTP `422` 且不向上游发起无效转发

### Requirement: 有界前置召回注入与回合后异步记忆抓取
代理 SHALL 在转发前提取最后一条 `user` 纯文本，按 `<=200ms` 默认超时调用 MemoHub Core `POST /v1/spaces/{space_id}/recall`（`X-MemoHub-Bypass: 1` 或无文本时跳过），将命中记忆封装为 `<memohub_context>` 注入 OpenAI 首条 `system` 或 Anthropic 顶层 `system`。响应结束或 SSE 流关闭后，代理 MUST 异步截取有界本轮 `user`+`assistant` 文本调用 `POST /v1/spaces/{space_id}/retain`。

#### Scenario: 前置召回命中后注入上下文并在流关闭后异步触发 retain
- **WHEN** MemoHub Core 正常在线且客户端通过代理完成一次对话（含流式与非流式）
- **THEN** 上游收到的请求 MUST 包含 `<memohub_context>` 记忆片段，且响应结束后后台任务 MUST 向 MemoHub Core 发送有界 `POST /v1/spaces/{space_id}/retain`

#### Scenario: X-MemoHub-Bypass 请求头跳过注入与抓取
- **WHEN** 客户端携带 `X-MemoHub-Bypass: 1` 发送对话请求
- **THEN** 代理 MUST 跳过 MemoHub 召回与后置抓取，直接将剥离私有头后的原请求转发至上游

### Requirement: 100% Fail-Open 容错保证
当 MemoHub Core 不可达、响应 `5xx/401/403` 或召回超过预算超时时，代理 MUST 严格 Fail-Open：立刻放行原请求至上游 LLM，不得因记忆中台故障阻塞对话或返回错误；异步 `retain` 失败 MUST 静默吞吐且不中断或污染下游响应流。

#### Scenario: MemoHub Core 离线或召回超时时对话零阻塞透传
- **WHEN** `MEMOHUB_URL` 指向不可达端口或延迟 500ms（超过 200ms 预算）的模拟服务并发送请求
- **THEN** 代理 MUST 在超时预算边界内放弃注入并透明转发上游 LLM，客户端 MUST 正常收到上游 HTTP `200` 响应

### Requirement: 服务端上游白名单防 SSRF、身份上下文与凭据零落盘隔离
代理 MUST 仅允许转发至服务端环境变量配置的上游基址（`MEMOHUB_PROXY_OPENAI_UPSTREAM`、`MEMOHUB_PROXY_ANTHROPIC_UPSTREAM`）及可选白名单 `MEMOHUB_PROXY_ALLOWED_UPSTREAM_HOSTS`，严禁接受客户端任意上游 URL 覆写头（如 `X-Target-URL` / `X-Upstream-URL`）。身份默认取服务端环境变量，支持可选 `X-MemoHub-*` 覆写且转发上游前 MUST 全部剥离；调用方 `Authorization`/`x-api-key` 仅纯内存透传给上游，代理调 MemoHub Core 独立使用 `MEMOHUB_API_KEY`，严禁交叉泄露、落盘或打印明文凭据。

#### Scenario: 拒绝客户端上游 URL 覆写头与非白名单配置防 SSRF
- **WHEN** 请求携带 `X-Upstream-URL: http://169.254.169.254/`，或服务端配置的上游主机不在 `MEMOHUB_PROXY_ALLOWED_UPSTREAM_HOSTS` 白名单中
- **THEN** 代理 MUST 忽略客户端任意 URL 覆写头仅走服务端配置地址，且启动/请求校验命中非白名单上游主机时 MUST 拒绝转发并返回错误

#### Scenario: 上游 LLM Key 与 MemoHub API Key 严格双向隔离且零日志泄露
- **WHEN** 客户端携带 `Authorization: Bearer sk-client-upstream-secret` 与 `X-MemoHub-Space-Id: team:eng` 经代理访问上游，且服务端配置了 `MEMOHUB_API_KEY=mh-core-secret`
- **THEN** 上游请求 MUST 收到 `sk-client-upstream-secret` 且不含 `X-MemoHub-*` 与 `mh-core-secret`；MemoHub Core 请求 MUST 仅收到 `mh-core-secret` 且不含 `sk-client-upstream-secret`；代理异常日志 MUST 脱敏不输出任何明文 Key

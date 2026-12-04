# Design

## Context

MemoHub v0.1 与 v0.2 M1/M2 已在「1 厚内核 + 3 层薄壳」架构下完成核心双模存储、槽位/事件与审批队列。本阶段（v0.2 M3）聚焦在**绝不触碰核心数据库表与内核逻辑**的前提下，横向补齐两类薄壳接入面：
1. **零代码透明代理薄壳 `src/memohub/proxy/`**（CLI `memohub proxy` + Docker Compose `proxy` profile）：让任何仅能修改 `BASE_URL` 的 OpenAI / Anthropic 客户端自动获得前置记忆召回与回合后异步记忆抓取；
2. **4 套多端原生薄壳适配器**：`plugins/cursor/`、`plugins/codex/`、`plugins/opencode/`、`src/memohub/adapters/agentscope.py`。

本设计完全建立在已冻结的 `/grill-me` 决策（A2 身份上下文与凭据双向隔离）与 `AGENTS.md` 8 条红线之上。

## Goals / Non-Goals

**Goals:**
- `src/memohub/proxy/`、`src/memohub/adapters/` 与所有 `plugins/*` 严格满足薄壳 AST 架构边界（零 `memohub.core`/`memohub.storage`/DB 驱动导入，零 `.repo` 访问），仅通过 HTTP REST 与 MemoHub Core 通信；
- Proxy 同时支持 OpenAI `POST /v1/chat/completions` 与 Anthropic `POST /v1/messages`，`stream=true` 全程零整包缓冲实时透传 SSE chunk，前置召回严格受 `<=200ms` 预算约束，100% Fail-Open；
- 严格服务端上游地址白名单防 SSRF，彻底隔离客户端上游 LLM 凭据与 Proxy→MemoHub Core 的 `MEMOHUB_API_KEY`，零落盘、零日志打印；
- 4 套多端薄壳开箱可用、零重依赖、全部通过 Windows UTF-8 与离线 Fail-Open 自动化测试。

**Non-Goals:**
- 不新增或修改任何 SQLite/PostgreSQL 数据库表、迁移脚本、`StorageRepository` 方法或 `cascade_erase_subject` 逻辑（现有 9 表擦除零残留契约保持不变，因为 M3 薄壳不落地任何独立持久化状态）；
- 不修改现有 `/v1/*` Core REST API 与 `docs/openapi.json`（Proxy 为独立 FastAPI 应用运行于独立端口 `8767`）；
- 不实现模型计费、供应商自动路由/重试、或请求/响应明文持久化日志；
- 不涉及 M4 64 题评测/Judge 或任何 v0.3–v1.0 特性（如 `refs/*.md` 卸载、轻图、Reflect/Dream）。

## Decisions

### 1. 存储、DDL 与零残留边界确认
- **决策**：M3 为纯无状态薄壳层，**零数据库 DDL 变更、零本地落盘文件、零新增持久表**。
- **双库与擦除协同**：Proxy 与 4 套适配器产生的所有记忆均通过 `POST /v1/spaces/{space_id}/retain` 经由既有 `MemoHubEngine` 写入 SQLite / PostgreSQL（FORCE RLS）9 表体系，因此既有的双库对称性、CAS 并发锁、`WriteGuard` 守卫与 `cascade_erase_subject` 9 表零残留契约天然完整继承，无任何绕过或额外残留面。

### 2. Proxy 模块拆分与 ASGI/HTTPX 架构（`src/memohub/proxy/`）
- `src/memohub/proxy/config.py`：`ProxyConfig`（dataclass + `from_env()`），集中管理：
  - 监听：`host="127.0.0.1"`、`port=8767`；
  - 上游白名单：`openai_upstream`（默认 `https://api.openai.com/v1`）、`anthropic_upstream`（默认 `https://api.anthropic.com`）、`allowed_upstream_hosts`（逗号分隔主机名集合；非空时强制校验两个上游 URL 的 scheme 必须为 `http`/`https` 且 hostname 必须命中白名单，未通过抛出 `ConfigurationError`）；
  - MemoHub Core 接入：`memohub_url`（默认 `http://127.0.0.1:8765`）、`memohub_api_key`（默认读 `MEMOHUB_API_KEY`）、默认身份 `tenant_id` / `space_id` / `user_id` / `agent_id`（`MEMOHUB_PROXY_*` 回退 `MEMOHUB_*`）；
  - 预算与边界：`recall_timeout_ms=200`、`recall_budget_tokens=1024`、`recall_top_k=5`、`retain_timeout_ms=1500`、`retain_max_chars=4000`、`upstream_timeout_s=120.0`。
- `src/memohub/proxy/protocol.py`：纯函数协议适配器（无 I/O，易单测）：
  - **OpenAI**：从 `messages` 尾部提取最后一条 `user` 纯文本（兼容 `str` 与 `[{"type":"text","text":...}]`，跳过 `image_url` 等多模态块不改动）；将 `<memohub_context>...</memohub_context>` 合并到首个 `system`/`developer` 消息末尾（无则前置插入新 `system` 消息，原对象深拷只改文本不丢 `tools`/`tool_calls`/多模态）；SSE 解析逐行扫描 `data: {...}` 提取 `choices[*].delta.content` 累加到有界字符串缓冲（超出 `retain_max_chars` 停止追加，不影响下游 chunk 透传）。
  - **Anthropic**：从 `messages` 尾部提取最后一条 `user` 纯文本（兼容 `str` 与 `[{"type":"text","text":...}]`）；将 `<memohub_context>...</memohub_context>` 合并到顶层 `system`（兼容 `str`、`list[dict]` 或缺失）；SSE 解析提取 `content_block_delta` 中的 `delta.text` 累加到有界字符串缓冲。
- `src/memohub/proxy/app.py`：`create_proxy_app(config, *, upstream_client_factory=None, memohub_client_factory=None)`：
  - 依赖注入 `client_factory` 使自动化测试可直接在内存通过 `httpx.MockTransport` 或 `ASGITransport` 注入真实 MemoHub Core + 模拟慢速/离线/流式上游，无需真网。
  - **身份解析与头剥离**：读取可选 `X-MemoHub-Tenant-Id` / `X-MemoHub-Space-Id` / `X-MemoHub-User-Id` / `X-MemoHub-Agent-Id` 覆写默认上下文；识别 `X-MemoHub-Bypass: 1`；向上游转发时**严格白名单复制**请求头（OpenAI 仅透传 `Authorization`、`OpenAI-Organization`、`OpenAI-Project`、`Accept`、`Content-Type`；Anthropic 仅透传 `x-api-key`、`anthropic-version`、`anthropic-beta`、`Authorization`、`Accept`、`Content-Type`），彻底阻断 `X-MemoHub-*`、`X-Upstream-URL`、`X-Target-URL`、`Host` 等任意头穿透与 SSRF。
  - **流式零缓冲转发**：使用 `upstream_client.build_request(...)` + `await upstream_client.send(req, stream=True)`，拿到响应状态码与媒体类型后直接返回 `StreamingResponse`；异步生成器每收到 `aiter_bytes()` 分块立即 `yield chunk`，同时把副本送入轻量行缓冲器提取文本；在 `finally` 中关闭上游流并在存在有效 `user` 文本且非 bypass 时通过 `asyncio.create_task` 触发后台 `retain`（用 `app.state.background_tasks: set[asyncio.Task]` 强引用防止 GC 丢失，lifespan 关闭时等待短时收尾）。
  - **100% Fail-Open 与安全脱敏**：前置 `recall` 使用 `asyncio.wait_for(..., timeout=recall_timeout_ms / 1000.0)`，捕获所有 `Exception` 直接降级放行原请求；后置 `retain` 捕获所有 `Exception` 静默收尾；任何调试输出统一替换已知 Secret 文本为 `[REDACTED]`。

### 3. CLI 与 Docker Compose 集成
- `src/memohub/cli.py`：新增 `memohub proxy` 子命令（支持 `--host`、`--port`、`--memohub-url`、`--openai-upstream`、`--anthropic-upstream`、`--allowed-hosts`、`--recall-timeout-ms`、`--check-only`）；同时在 `pyproject.toml` 注册 `memohub-proxy = "memohub.proxy.app:main"`，方便容器独立入口启动。
- `docker-compose.yml`：新增 `memohub-proxy` 服务（`profiles: ["proxy"]`、`PYTHONUTF8: "1"`、依赖健康的 `memohub-api`、`MEMOHUB_URL: http://memohub-api:8765`、默认回环端口 `127.0.0.1:${MEMOHUB_PROXY_PORT:-8767}:8767`、零 volume 挂载）。

### 4. 4 套多端原生薄壳适配器设计
| 适配器 | 位置 | 技术形态 | 生命周期与 Fail-Open 契约 |
| --- | --- | --- | --- |
| **Cursor** | `plugins/cursor/` | `hooks.json` + stdlib-only `scripts/memohub_cursor_hook.py` + `README.md` | `session-start`（`/profile`）/`before-submit`（`/recall`）/`stop`（`/retain`，`harness="cursor"`）；`-X utf8` + 双引号路径 + 异常退出码 `0` |
| **Codex CLI** | `plugins/codex/` | stdlib-only `scripts/memohub_codex_notify.py` + `config.example.toml` + `README.md` | 消费 Codex `notify` JSON（`sys.argv[1]` 或 `stdin`），提取最近 `user`/`assistant` 轮次异步 `POST /retain`（`harness="codex"`）；异常退出码 `0` |
| **OpenCode** | `plugins/opencode/` | 零依赖 ESM `index.mjs` + `package.json` + `README.md` | 导出 `createMemoHubPlugin(opts)`，纯原生 `fetch` + `AbortSignal.timeout`，支持 `beforePrompt`（`/profile`+`/recall`）与 `afterTurn`（`/retain`，`harness="opencode"`），全异常 Fail-Open |
| **AgentScope** | `src/memohub/adapters/agentscope.py` | 零强依赖 Python（仅 `httpx` + `pydantic`/stdlib） | 提供 `MemoHubAgentScopeMemory`（异步 `record_to_memory`/`retrieve_from_memory` 与同步包装 `record`/`retrieve`），支持鸭子类型 `Msg`（`.name`/`.role`/`.content` 或 `dict`/`str`），默认 `fail_open=True` |

### 5. 薄壳 AST 架构边界门禁扩展
- 在测试套件扩展 AST 静态扫描范围，覆盖：
  - `src/memohub/proxy/**/*.py`
  - `src/memohub/adapters/**/*.py`
  - `plugins/cursor/scripts/*.py`
  - `plugins/codex/scripts/*.py`
  - （与现有 `mcp_server/`、`cli.py`、`compat_mem0.py`、`plugins/claude-code/scripts/` 一起）
- 统一禁止导入 `memohub.core`、`memohub.storage`、`sqlite3`、`sqlite_vec`、`psycopg`、`jieba` 及禁止 `.repo` 属性访问；并扩展 `ruff check` 覆盖 `plugins/cursor/scripts` 与 `plugins/codex/scripts`（同步 `.github/workflows/ci.yml`）。

## Risks / Trade-offs

- **[Risk] Proxy 客户端流中断导致后台 `retain` 未触发或任务泄漏** → 在 SSE 生成器 `finally` 块使用 `app.state.background_tasks` 管理带 `add_done_callback(tasks.discard)` 的后台任务，且仅在成功读取到非空文本且流正常或有效部分输出时触发有界提交；lifespan shutdown 等待短暂收尾并取消超期任务。
- **[Risk] `httpx` 读取环境变量代理导致回环测试（`127.0.0.1`）被本机代理劫持** → 对回环 `MEMOHUB_URL` 与本地上游采用 `trust_env=False`（复用 MemoHub 既有防回环代理劫持经验），避免 Windows 宿主机 `HTTP_PROXY` 干扰本地联调。
- **[Risk] 测试环境可能未安装 Node.js 导致 `plugins/opencode/index.mjs` 无法跑 JS 单测** → Python 测试首先无条件做静态契约校验（`package.json` 零重依赖、导出函数、Fail-Open `try/catch`、`AbortSignal.timeout`、无 DB/core 导入）；若检测到 `shutil.which("node")` 则额外运行真实 Node ESM 端到端 mock server 冒烟测试（确保在 GitHub Actions `ubuntu-latest` 预装 Node 环境下自动实跑）。

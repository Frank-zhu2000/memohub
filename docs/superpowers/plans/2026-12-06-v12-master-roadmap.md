# MemoHub v1.2 Master Roadmap（多模态加密附件 × 外部数据源增量连接器 × 全量门面与真机发版）

> 状态：已通过 `/grill-me` **9/9 决策全部拍板**（基线：`v1.1.0 @ f7f774b`）
> 执行模式：OpenSpec (`spec-driven`) + `/swarm` 并行协作与独立审校 + TDD + PR Merged（3-Job CI 全绿后 Squash Merge + OpenSpec Archive）

---

## 1. 9/9 `/grill-me` 拍板总则

1. **发布与门面节奏**：跳过 `v1.1.0` 门面刷新与 GitHub Release，直接启动 `v1.2.0` 开发；全量门面刷新（`README.md`、`README_EN.md`、`INSTALL.md`、8 张 SVG、`site/` 官网、架构/数据流图、`/console` 实景截图）与 GitHub Release 统一在 **`v1.2-M4`** 一次收口。
2. **多模态全模态覆盖（纯 HTTP 可插拔、零重依赖）**：
   - **图片 VLM**（PNG/JPEG/WebP）：统一 OpenAI 兼容多模态视觉接口 `MEMOHUB_VLM_*`（兼容百炼 Qwen-VL / StepFun Step-1V 等）；
   - **富文档解析**（PDF / Markdown / Code）：可插拔 `MEMOHUB_MINERU_*`（支持 MinerU Cloud v4 异步轮询 + 自托管同步接口）+ 零重依赖本地 Markdown / Code AST 骨架解析器；缺 MinerU 配置却传 PDF 时按红线 #3 快速抛 `ConfigurationError`；
   - **音视频转写 ASR**（MP3/WAV/M4A/OGG/MP4/WebM）：可插拔 `MEMOHUB_ASR_*`（支持 OpenAI Whisper 兼容 `/audio/transcriptions` 如 StepFun + 百炼 DashScope 异步转写），**零强绑本地 `ffmpeg`**（仅在 PATH 检测到 `ffmpeg` 时可选提取视频音轨，否则对不支持直传的视频格式抛清晰 `InvalidInputError`）；
   - 所有解析文本（VLM 描述/OCR、MinerU Markdown、ASR 带 `[mm:ss]` 时间戳字幕）**强制统一经过 `WriteGuard` 脱敏与注入拦截**。
3. **同步/异步双协议执行**：`POST /v1/spaces/{space_id}/attachments` 先完成 MIME/魔数/大小校验与存储落盘，再支持 `mode=sync|async|auto`，由 DB `memory_attachments.parse_status`（`pending`/`processing`/`done`/`failed`）驱动跟踪，支持状态轮询与安全重试，不阻塞短连接且不引入 Celery。
4. **双模二进制存储与 RTBF 毁钥零残留**：
   - 引入 `AttachmentBlobStore` 抽象：Personal 模式默认落 `./data/attachments/{tenant}/{subject_hash}/{att_id}`（配置 KMS 主密钥时 `AES-256-GCM` 密文落盘，未配置则受控目录 + SHA-256 完整性校验，RTBF 擦除物理清零并回扫 0 残留）；
   - Team 模式强制复用既有 **KMS 主体共享 DEK + S3/MinIO**，RTBF 一次毁钥同时令冷归档与全部多模态二进制原件永久不可逆失效；
   - 所有附件字节数实时计入租户 `max_storage_bytes` 配额，模型调用记入 `usage_ledger`（新增 `vlm` / `parse` / `asr` 操作类型）。
5. **按模态智能入库分流与受保护原件回看**：
   - 默认分流：图片默认 `ingest_mode="both"`（既存 `memory_resources` 供 RAG/grep，又将脱敏 VLM 描述送入 L1 事实抽取）；PDF/文档与音视频转写默认 `ingest_mode="rag_only"`（保留页码/行号/`[mm:ss]` 时间戳切块，防稀释 L1 记忆配额并省 5× LLM 费用），均支持参数 `ingest_mode="rag_only"|"memory"|"both"` 覆盖；
   - 通过 `GET /v1/attachments/{att_id}/content` 提供受四档 ACL / PG `FORCE RLS` 强制校验的流式原件回看（自动透明解密 + 密文篡改 `502` / 毁钥 `410`），通过 `mem://.../attachments/<att_id>` 提供 L0/L1/L2 渐进阅读。
6. **外部数据源连接器分层与首发清单**：
   - 内核落双模游标表 `sync_connectors` + `sync_cursors`（PG16 `FORCE RLS`，全仓累计 25 张隔离表）；
   - 全部抓取/监听逻辑位于纯 HTTP 薄壳（严守薄壳 AST 门禁，通过 `/v1/*` 写入与删源同步）；
   - 首发 4 类：① 本地热监听 **`memohub watch <dir>`**、② Git 仓库/提交历史增量导入 **`memohub ingest-git <repo>`**、③ 扩展 `/events` 支持 **CloudEvents 1.0** 并按 `occurred_at` 自动建因果边、④ **GitHub（Issue/PR/Docs）+ 飞书（云文档/知识库）**纯 HTTP 增量连接器（`memohub sync`）。
7. **连接器凭据零落库、ACL 映射与删源联动**：
   - `sync_connectors` 仅存 `credential_ref`（`env:<VAR_NAME>` 引用），**严禁任何明文 Token/Secret 落 DB**；
   - 默认最严可见性（`private`/`restricted`），仅空间 `owner` 或租户 `admin` 可配置写入 `team` 空间，防止私有文档洗白进团队空间；
   - 上游源文档删除时自动向内核提交 Tombstone 软失效对应 `memory_resources`/`resource_chunks`，并触发 `RetractionService` 级联撤回受影响派生观察。
8. **`/console` 与 MCP 薄壳同步升级**：
   - 零构建 `/console` 增补「多模态上传与原件/脱敏文本预览」与「外部连接器游标状态看板」（零 Node 构建、零外部 CDN、零 `innerHTML`）；
   - MCP 扩充至 **15 工具**（新增 `memory_read_attachment`、`memory_connector_status`）。
9. **执行节奏与真机联调停顿点**：
   - **`v1.2-M1` → `v1.2-M2` → `v1.2-M3`** 全程离线确定性 `httpx.MockTransport` TDD + `/swarm` 研发与独立整分支审校 + PR Merged + 3-Job CI 全绿自动推进；
   - 进入 **`v1.2-M4` 发版前暂停一次**，提示用户在本地 gitignored `.env` 填入百炼 / MinerU / StepFun 凭据，跑完 `@pytest.mark.live` 真机多模态 + 真机 MemoryBench 实测后，再写验收报告、全量刷新门面与发布 `v1.2.0` Tag & GitHub Release。

---

## 2. 刻意排除范围（Non-Goals）

- 严禁在核心或镜像中捆绑本地 PyTorch / Whisper / PaddleOCR / EasyOCR / `ffmpeg` 重型权重或二进制；
- 不做 FUSE/NFS 驱动、Electron 桌面端、Notion/Slack/钉钉连接器（留待 `v1.3` 插件化）；
- 不做 Go 独立 OBO+Replay 网关、大租户独立 PG Schema（留待 `v2.0`）。

---

## 3. 四阶段 OpenSpec 里程碑切分（M1 – M4）

| 里程碑 | OpenSpec Change ID | 核心交付 | 硬门禁 |
| :--- | :--- | :--- | :--- |
| **v1.2-M1** | `v12-m1-multimodal-attachments` | `011_v12_attachments.sql`（23 表 PG `FORCE RLS`）；`AttachmentBlobStore`（本地受控/加密 ↔ KMS+S3 共享 DEK）；`VlmClient` / `MinerUClient` / `AsrClient` / `MarkdownCodeParser`；`POST /v1/spaces/{space_id}/attachments`（sync/async）、`GET /v1/attachments/{id}[/content]`、`DELETE /v1/attachments/{id}`、`mem://.../attachments/`；`WriteGuard` + `max_storage_bytes` + `usage_ledger`（`vlm`/`parse`/`asr`）+ 23 表 RTBF 毁钥零残留 | 23 表 PG `FORCE RLS` 契约全绿；跨租户/四档 ACL 原件与解析文本 0 泄露；23 表 + 本地/S3 附件擦除 0 残留；缺配置 `ConfigurationError` 快速失败 |
| **v1.2-M2** | `v12-m2-watch-git-cloudevents` | `012_v12_connectors_and_cursors.sql`（`sync_connectors`、`sync_cursors`，25 表 PG `FORCE RLS`）；连接器注册/游标/删源 Tombstone REST API；跨平台本地监听薄壳 `memohub watch <dir>`；Git 仓库与历史增量导入 `memohub ingest-git <repo>`；CloudEvents 1.0 事件入口与自动因果边 | 25 表 PG `FORCE RLS` 契约全绿；凭据零落库校验；源删自动失效 + 派生观察级联撤回；薄壳 AST 门禁 0 违规 |
| **v1.2-M3** | `v12-m3-github-feishu-console-mcp` | GitHub（Issue/PR/Docs）与飞书（云文档/知识库）纯 HTTP 增量同步薄壳（`memohub sync`）；MCP 第 14/15 工具（`memory_read_attachment`、`memory_connector_status`）；`/console` 零构建多模态上传预览与连接器游标看板 | 离线全量 Mock 同步 + 删源回退全绿；`/console` 零 `innerHTML` / CSP 安全头 + 薄壳 AST 门禁全绿；15 MCP 工具全绿 |
| **v1.2-M4** | `v12-m4-benchmarks-live-showcase-release` | **（启动前暂停等用户本地 `.env` 联调）** 192 题双语 `Q1–Q24` 默认基准（兼容 160/128/96/64/40）+ 真机多模态（百炼/MinerU/StepFun）与 MemoryBench 实测 + 全量门面刷新（README/README_EN/INSTALL/8 SVG/`site/` 官网/架构图/`/console` 截图）+ `memohub-cloud` 25 表 `FORCE RLS` 全栈验收 + `v1.2.0` Tag & GitHub Release | 192/160/128/96/64/40 六套基准 + MemoryBench 100% PASS；3-Job CI + Helm 全绿；GitHub Release `v1.2.0` 发布 |

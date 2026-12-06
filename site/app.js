/* MemoHub Enterprise Showcase — Zero-CDN, Zero-XSS ES Module Client (v1.2.0) */

const SVG_ASSETS = Object.freeze({
  arch: {
    light: "assets/memohub-architecture-light.svg",
    dark: "assets/memohub-architecture-dark.svg",
  },
  dataflow: {
    light: "assets/memohub-dataflow-light.svg",
    dark: "assets/memohub-dataflow-dark.svg",
  },
});

const CONSOLE_SHOTS = Object.freeze({
  explore: {
    light: "assets/console/console-explore-light.png",
    dark: "assets/console/console-explore-dark.png",
    captionKey: "tour.capExplore",
    route: "/console · explore",
  },
  attachments: {
    light: "assets/console/console-attachments-light.png",
    dark: "assets/console/console-attachments-dark.png",
    captionKey: "tour.capAttachments",
    route: "/console · attachments",
  },
  connectors: {
    light: "assets/console/console-connectors-light.png",
    dark: "assets/console/console-connectors-dark.png",
    captionKey: "tour.capConnectors",
    route: "/console · connectors",
  },
  reviews: {
    light: "assets/console/console-reviews-light.png",
    dark: "assets/console/console-reviews-dark.png",
    captionKey: "tour.capReviews",
    route: "/console · reviews",
  },
  erasure: {
    light: "assets/console/console-erasure-light.png",
    dark: "assets/console/console-erasure-dark.png",
    captionKey: "tour.capErasure",
    route: "/console · rtbf",
  },
  quotas: {
    light: "assets/console/console-quotas-light.png",
    dark: "assets/console/console-quotas-dark.png",
    captionKey: "tour.capQuotas",
    route: "/console · finops",
  },
  slotsAcl: {
    light: "assets/console/console-slots-acl-light.png",
    dark: "assets/console/console-slots-acl-dark.png",
    captionKey: "tour.capSlotsAcl",
    route: "/console · slots-acl",
  },
  graph: {
    light: "assets/console/console-graph-light.png",
    dark: "assets/console/console-graph-dark.png",
    captionKey: "tour.capGraph",
    route: "/console · graph",
  },
});

const ECOSYSTEM_ITEMS = Object.freeze([
  {
    name: "Claude Code",
    tag: "Hook · Fail-Open",
    zh: "SessionStart / UserPromptSubmit / Stop 原生钩子，零额外 Tool Call。",
    en: "Native lifecycle hooks with zero extra tool calls and strict fail-open safety.",
    href: "https://github.com/Frank-zhu2000/memohub/blob/main/plugins/claude-code/README.md",
  },
  {
    name: "Cursor",
    tag: "Hook · Stdlib",
    zh: "纯 Python 标准库原生 Hook，支持双引号路径与 Windows UTF-8。",
    en: "Pure-stdlib native hooks engineered for cross-platform UTF-8 reliability.",
    href: "https://github.com/Frank-zhu2000/memohub/blob/main/plugins/cursor/README.md",
  },
  {
    name: "Codex & OpenCode",
    tag: "Notify / ESM",
    zh: "Codex notify 回合捕获与 OpenCode 零依赖原生 ESM 插件。",
    en: "Codex turn-capture notify hook plus zero-dependency OpenCode ESM plugin.",
    href: "https://github.com/Frank-zhu2000/memohub/blob/main/plugins/codex/README.md",
  },
  {
    name: "MCP Server",
    tag: "15 Tools · /mcp/{space}",
    zh: "纯 HTTP 薄壳，新增附件读取与连接器状态，支持空间级 mh_sk_ 密钥。",
    en: "15 pure-HTTP tools including attachment reads, connector status & space keys.",
    href: "https://github.com/Frank-zhu2000/memohub/blob/main/packages/agent-plugin/skills/memohub-memory/SKILL.md",
  },
  {
    name: "External Sync",
    tag: "watch / git / GitHub / 飞书",
    zh: "0 内核导入纯 HTTP 连接器，SHA-256 / ETag 增量同步与删源 :tombstone。",
    en: "Zero-core-import HTTP connectors with incremental cursors and :tombstone.",
    href: "https://github.com/Frank-zhu2000/memohub/blob/main/INSTALL.md",
  },
  {
    name: "CloudEvents 1.0",
    tag: "HMAC · CAUSAL",
    zh: "原生接收 application/cloudevents+json，HMAC 验签并建同桶因果边。",
    en: "Ingests application/cloudevents+json with HMAC verification & CAUSAL links.",
    href: "https://github.com/Frank-zhu2000/memohub/blob/main/docs/openapi.json",
  },
  {
    name: "Zero-Code LLM Proxy",
    tag: "OpenAI / Anthropic",
    zh: "透明代理 SSE 流式对话，自动注入与捕获记忆且 SSRF 白名单隔离。",
    en: "Transparent SSE proxy injecting and capturing memory with SSRF allowlists.",
    href: "#quickstart",
  },
  {
    name: "Mem0 Compatibility",
    tag: "/compat/mem0",
    zh: "兼容 /v1/memories 与 /v3/memories/*，现有 Mem0 客户端平滑迁移。",
    en: "Drop-in /v1/memories & /v3/memories/* base URL for seamless migration.",
    href: "https://github.com/Frank-zhu2000/memohub/blob/main/docs/openapi.json",
  },
  {
    name: "Plugins & Adapters",
    tag: "SKILL · AgentScope",
    zh: "Agent Plugins 1.0 便携包与零重依赖 AgentScope Python 适配器。",
    en: "Portable Agent Plugins 1.0 bundle and standalone AgentScope adapter.",
    href: "https://github.com/Frank-zhu2000/memohub/blob/main/packages/agent-plugin/README.md",
  },
]);

const DIAGRAM_PAGES = Object.freeze({
  arch: "diagrams/memohub-architecture.html",
  dataflow: "diagrams/memohub-dataflow.html",
});

const I18N = {
  zh: {
    "nav.arch": "架构",
    "nav.enterprise": "能力",
    "nav.console": "控制台",
    "nav.eco": "生态",
    "nav.bench": "验证",
    "nav.start": "部署",
    "btn.themeLight": "浅色",
    "btn.themeDark": "深色",
    "hero.meta": "v1.2.0 · Apache-2.0",
    "hero.title": "让企业 AI 拥有可治理的记忆",
    "hero.subtitle": "一套内核，从本地 SQLite 到企业集群。多模态解析、外部库同步、四档隔离与可验证遗忘。",
    "hero.ctaStart": "快速开始",
    "hero.ctaArch": "查看架构",
    "preview.tabAcl": "权限隔离",
    "preview.tabMultimodal": "多模态同步",
    "preview.tabRtbf": "遗忘证明",
    "preview.tabQuota": "实时配额",
    "kpi.eval": "Q1–Q24 双语基准",
    "kpi.zero": "越权泄露与 25 表残留",
    "kpi.scale": "PG16 FORCE RLS 表 / MCP 工具",
    "kpi.tests": "自动化测试全绿",
    "arch.title": "全景架构",
    "arch.tabOverview": "系统分层",
    "arch.tabFlow": "核心链路",
    "arch.modeInteractive": "交互",
    "arch.modeSvg": "SVG",
    "arch.openFull": "全屏 ↗",
    "dual.title": "同核双模",
    "dual.personal": "Personal · 个人单机",
    "dual.enterprise": "Enterprise · 企业集群",
    "dual.r1": "存储与检索",
    "dual.r1p": "SQLite · sqlite-vec · jieba FTS5",
    "dual.r1e": "PostgreSQL 16 · pgvector · 25 表 FORCE RLS",
    "dual.r2": "多模态与密文",
    "dual.r2p": "VLM / MinerU / ASR · 本地 AES-256-GCM 附件",
    "dual.r2e": "KMS 共享 DEK · S3 / MinIO 附件与密文冷归档",
    "dual.r3": "加速与合规",
    "dual.r3p": "进程内缓存 · 透明 Markdown · 全量级联擦除",
    "dual.r3e": "Redis 7 原子限流 · 毁钥擦除与 HMAC 签名证书",
    "dual.r4": "接入与同步",
    "dual.r4p": "Claude / Cursor / Codex · 15 MCP · watch / git",
    "dual.r4e": "REST (87 ops) · 8 面板台 · GitHub / 飞书 · Helm",
    "ent.title": "核心治理与多模态能力",
    "ent.m1Title": "多模态密文与冷热分层",
    "ent.m1Desc": "纯 HTTP 可插拔解析图片 VLM、PDF MinerU 与音视频 ASR；附件与冷归档共用主体 DEK 执行 AES-256-GCM 加密，篡改返 502、毁钥返 410。",
    "ent.m2Title": "纯 HTTP 外部知识库同步",
    "ent.m2Desc": "AST 门禁 0 内核导入连接器增量同步本地目录、Git、GitHub 与飞书，仅存 env 引用凭据，支持 CloudEvents 1.0 与删源 :tombstone。",
    "ent.m3Title": "零越权隔离与可验证 RTBF",
    "ent.m3Desc": "SQL 四档 ACL 下推叠加 25 张 PG16 FORCE RLS 表；擦除前零副作用预演，毁钥并回扫 25 表与附件零残留后签发 HMAC-SHA256 证书。",
    "ent.m4Title": "四维配额与 8 面板控制台",
    "ent.m4Desc": "按租户实时管控并发、Token 与存储上限（429），内置零构建 /console 统一管理检索、审批、附件、连接器、轻图与成本审计。",
    "tour.title": "治理控制台",
    "tour.tabExplore": "检索溯源",
    "tour.tabAttachments": "多模态附件",
    "tour.tabConnectors": "外部连接器",
    "tour.tabReviews": "团队审批",
    "tour.tabErasure": "遗忘证书",
    "tour.tabQuotas": "配额成本",
    "tour.tabSlotsAcl": "槽位权限",
    "tour.tabGraph": "实体轻图",
    "tour.capExplore": "按 mem:// 分层渐进浏览、混合向量与中文 BM25 召回，以及带编号引用的 Reflect 溯源问答。",
    "tour.capAttachments": "上传图片/PDF/音视频，查看 WriteGuard 脱敏解析正文与安全光栅预览，支持密文回看、重解析与级联删除。",
    "tour.capConnectors": "统一管理本地目录、Git、GitHub 与飞书连接器、env:<VAR> 凭据引用徽章、游标账本与删源 :tombstone。",
    "tour.capReviews": "配置空间级审批策略，待审提案与主检索隔离零污染，支持逐条批准、拒绝与 CAS 一键撤回。",
    "tour.capErasure": "执行前零副作用预演 25 表与冷存附件影响，擦除并销毁主体 DEK 后签发防篡改 HMAC-SHA256 证书。",
    "tour.capQuotas": "四维实时租户配额进度监控、零 PII Prometheus 指标与五类模型操作成本台账。",
    "tour.capSlotsAcl": "管理带点号键名的双时间轴结构化槽位（CAS 乐观锁）与空间级 URI 前缀四档 ACL 授权。",
    "tour.capGraph": "零独立图库实现同可见性桶 1–2 跳实体与因果轻图，支持 as_of 历史快照与 Mermaid 导出。",
    "eco.title": "多端与同步生态",
    "bench.title": "全链路验证",
    "bench.filterAll": "全部",
    "bench.filterV01": "核心",
    "bench.filterV02": "治理",
    "bench.filterV03": "认知",
    "bench.filterV10": "企业",
    "bench.filterV11": "演化",
    "bench.filterV12": "多模态同步",
    "start.title": "三分钟启动",
    "start.tabAgent": "Agent 安装",
    "start.tabPersonal": "单机",
    "start.tabSync": "外部同步",
    "start.tabCompose": "Compose",
    "start.tabHelm": "Helm",
    "start.tabMcp": "评测与代理",
    "start.copy": "复制",
    "start.copied": "已复制",
    "footer.arch": "架构图",
    "footer.flow": "数据流",
    "footer.report": "验收报告",
  },
  en: {
    "nav.arch": "Architecture",
    "nav.enterprise": "Capabilities",
    "nav.console": "Console",
    "nav.eco": "Integrations",
    "nav.bench": "Verification",
    "nav.start": "Deploy",
    "btn.themeLight": "Light",
    "btn.themeDark": "Dark",
    "hero.meta": "v1.2.0 · Apache-2.0",
    "hero.title": "Governable Memory for Enterprise AI",
    "hero.subtitle": "One core from local SQLite to enterprise cluster—multimodal, synced, isolated, and provably erasable.",
    "hero.ctaStart": "Get Started",
    "hero.ctaArch": "Architecture",
    "preview.tabAcl": "Access",
    "preview.tabMultimodal": "Multimodal",
    "preview.tabRtbf": "Erasure",
    "preview.tabQuota": "Quotas",
    "kpi.eval": "Q1–Q24 Benchmark",
    "kpi.zero": "ACL Leak & 25-Table Residue",
    "kpi.scale": "PG16 RLS Tables / MCP Tools",
    "kpi.tests": "Automated Tests",
    "arch.title": "Architecture",
    "arch.tabOverview": "System",
    "arch.tabFlow": "Dataflow",
    "arch.modeInteractive": "Interactive",
    "arch.modeSvg": "SVG",
    "arch.openFull": "Fullscreen ↗",
    "dual.title": "One Core, Two Profiles",
    "dual.personal": "Personal · Local",
    "dual.enterprise": "Enterprise · Cluster",
    "dual.r1": "Storage & Search",
    "dual.r1p": "SQLite · sqlite-vec · jieba FTS5",
    "dual.r1e": "PostgreSQL 16 · pgvector · 25-Table FORCE RLS",
    "dual.r2": "Multimodal & Blobs",
    "dual.r2p": "VLM / MinerU / ASR · Local AES-256-GCM blobs",
    "dual.r2e": "Shared KMS DEK · S3 / MinIO attachments & cold archive",
    "dual.r3": "Cache & Compliance",
    "dual.r3p": "In-process cache · Readable Markdown · Cascade wipe",
    "dual.r3e": "Redis 7 atomic limits · Key shredding & HMAC certs",
    "dual.r4": "Access & Sync",
    "dual.r4p": "Claude / Cursor / Codex · 15 MCP · watch / git",
    "dual.r4e": "REST (87 ops) · 8-Panel UI · GitHub / Feishu · Helm",
    "ent.title": "Governance & Multimodal Core",
    "ent.m1Title": "Encrypted Multimodal & Tiering",
    "ent.m1Desc": "Pluggable pure-HTTP VLM, MinerU v4 PDF, and ASR parsers. Attachments and cold archives share per-subject AES-256-GCM DEKs (tamper 502, shredded 410).",
    "ent.m2Title": "Pure-HTTP External Knowledge Sync",
    "ent.m2Desc": "AST-verified zero-core-import connectors sync local folders, Git, GitHub, and Feishu with env:<VAR> refs, CloudEvents 1.0, and :tombstone cleanup.",
    "ent.m3Title": "Zero-Leak Isolation & Signed RTBF",
    "ent.m3Desc": "SQL 4-tier ACL plus 25 PostgreSQL 16 FORCE RLS tables. Preview impact dry-run, shred DEKs with zero residue across all 25 tables, and verify HMAC-SHA256 certs.",
    "ent.m4Title": "4D Quotas & 8-Panel Console",
    "ent.m4Desc": "Enforce tenant QPS, token, item, and storage limits (HTTP 429) alongside a zero-build /console spanning recall, approvals, attachments, connectors, graph, and cost.",
    "tour.title": "Governance Console",
    "tour.tabExplore": "Explore",
    "tour.tabAttachments": "Attachments",
    "tour.tabConnectors": "Connectors",
    "tour.tabReviews": "Reviews",
    "tour.tabErasure": "RTBF Certs",
    "tour.tabQuotas": "Quotas",
    "tour.tabSlotsAcl": "Slots & ACL",
    "tour.tabGraph": "Light Graph",
    "tour.capExplore": "Drill down mem:// tiers, run hybrid vector + BM25 + graph recall, and answer via cited Reflect Q&A.",
    "tour.capAttachments": "Upload images, PDFs, or audio/video, inspect WriteGuard-sanitized chunks and safe raster previews, reparse, or cascade-delete.",
    "tour.capConnectors": "Inspect local watch, Git, GitHub, and Feishu connectors, env:<VAR> credential badges, cursor ledgers, and :tombstone actions.",
    "tour.capReviews": "Gate shared spaces with review policies, isolate pending drafts, and approve, reject, or CAS-retract entries.",
    "tour.capErasure": "Preview full 25-table and encrypted blob impact dry-run, shred subject DEKs, and verify HMAC-SHA256 certificates.",
    "tour.capQuotas": "Monitor 4D tenant quotas in real time alongside zero-PII Prometheus metrics and 5-operation USD cost ledgers.",
    "tour.capSlotsAcl": "Manage dotted-key bi-temporal structured slots (CAS locking) and URI-prefix 4-tier ACL grants.",
    "tour.capGraph": "Explore relational 1–2 hop entity and causal light graphs isolated by visibility buckets with Mermaid export.",
    "eco.title": "Harnesses & Sync Ecosystem",
    "bench.title": "Verified Coverage",
    "bench.filterAll": "All",
    "bench.filterV01": "Core",
    "bench.filterV02": "Policy",
    "bench.filterV03": "Cognition",
    "bench.filterV10": "Enterprise",
    "bench.filterV11": "Evolution",
    "bench.filterV12": "Multimodal",
    "start.title": "Deploy in Minutes",
    "start.tabAgent": "Agent Setup",
    "start.tabPersonal": "Local",
    "start.tabSync": "External Sync",
    "start.tabCompose": "Compose",
    "start.tabHelm": "Helm",
    "start.tabMcp": "Eval & Proxy",
    "start.copy": "Copy",
    "start.copied": "Copied",
    "footer.arch": "Architecture",
    "footer.flow": "Dataflow",
    "footer.report": "Report",
  },
};

const PREVIEW_PANELS = {
  acl: {
    zh: {
      rows: [
        { label: "私有记忆", sub: "仅本人可见，管理员亦无法越权读取", status: "private", tone: "danger" },
        { label: "智能体隔离", sub: "限定在当前 Agent 作用域内检索", status: "agent", tone: "accent" },
        { label: "团队共享", sub: "经空间授权或审批通过后可见", status: "team", tone: "ok" },
        { label: "受限路径与 RLS", sub: "URI 前缀授权 + 25 张 PG16 FORCE RLS 表兜底", status: "0 leakage", tone: "ok" },
      ],
    },
    en: {
      rows: [
        { label: "Private Scope", sub: "Owner only—blocked even for tenant admins", status: "private", tone: "danger" },
        { label: "Agent Scope", sub: "Isolated to the calling agent identity", status: "agent", tone: "accent" },
        { label: "Team Space", sub: "Authorized members & approved records", status: "team", tone: "ok" },
        { label: "Restricted + RLS", sub: "URI prefix grants backed by 25 FORCE RLS tables", status: "0 leakage", tone: "ok" },
      ],
    },
  },
  multimodal: {
    zh: {
      rows: [
        { label: "视觉与文档解析", sub: "VLM 视觉 + MinerU Cloud v4 预签名批量解析", status: "Pure HTTP", tone: "accent" },
        { label: "音视频转写", sub: "StepFun / Whisper / DashScope，零强制 ffmpeg", status: "0.96 s live", tone: "ok" },
        { label: "密文附件存储", sub: "本地 / S3 双模 AES-256-GCM，篡改 502 · 毁钥 410", status: "Shared DEK", tone: "ok" },
        { label: "外部知识库同步", sub: "watch / git / GitHub / 飞书 + CloudEvents 1.0", status: ":tombstone", tone: "accent" },
      ],
    },
    en: {
      rows: [
        { label: "Vision & PDF", sub: "OpenAI-compat VLM + MinerU Cloud v4 presigned batch", status: "Pure HTTP", tone: "accent" },
        { label: "Audio / Video ASR", sub: "StepFun / Whisper / DashScope with zero mandatory ffmpeg", status: "0.96 s live", tone: "ok" },
        { label: "Encrypted Blobs", sub: "Dual-profile AES-256-GCM: tamper 502, shredded 410", status: "Shared DEK", tone: "ok" },
        { label: "External Sync", sub: "watch / git / GitHub / Feishu + CloudEvents 1.0", status: ":tombstone", tone: "accent" },
      ],
    },
  },
  rtbf: {
    zh: {
      rows: [
        { label: "影响预演", sub: "擦除前零副作用盘点 25 表、附件与冷存对象", status: "dry_run", tone: "accent" },
        { label: "密钥销毁", sub: "毁弃主体共享 DEK，冷存与附件密文永久不可读", status: "410 Gone", tone: "danger" },
        { label: "独立回扫", sub: "25 表 DB、Redis、S3/本地附件与 .md 二次复检", status: "0 residue", tone: "ok" },
        { label: "合规证明", sub: "审计台账零明文 PII，签发防篡改校验凭证", status: "HMAC-SHA256", tone: "ok" },
      ],
    },
    en: {
      rows: [
        { label: "Impact Preview", sub: "Inspect all 25 tables, attachments & cold blobs dry-run", status: "dry_run", tone: "accent" },
        { label: "Key Shredding", sub: "Destroy shared subject DEK so ciphertext stays unreadable", status: "410 Gone", tone: "danger" },
        { label: "Zero-Residue Scan", sub: "Independent sweep across 25 tables, Redis, blobs & .md", status: "0 residue", tone: "ok" },
        { label: "Signed Certificate", sub: "Zero-PII audit log with tamper-evident verification", status: "HMAC-SHA256", tone: "ok" },
      ],
    },
  },
  quota: {
    zh: {
      meters: [
        { label: "实时并发", stat: "82 / 100 req/s", pct: 82, tone: "accent" },
        { label: "月度 Token 预算", stat: "1.84M / 2.00M", pct: 92, tone: "danger" },
        { label: "活跃记忆条目", stat: "14,280 / 50,000", pct: 29, tone: "base" },
        { label: "租户存储容量", stat: "412 MB / 1.0 GB", pct: 41, tone: "base" },
      ],
    },
    en: {
      meters: [
        { label: "Request Rate", stat: "82 / 100 req/s", pct: 82, tone: "accent" },
        { label: "Monthly Tokens", stat: "1.84M / 2.00M", pct: 92, tone: "danger" },
        { label: "Active Memories", stat: "14,280 / 50,000", pct: 29, tone: "base" },
        { label: "Storage Usage", stat: "412 MB / 1.0 GB", pct: 41, tone: "base" },
      ],
    },
  },
};

const BENCHMARKS = [
  { id: "Q1", group: "v01", zh: "偏好记忆与去重", en: "Preferences & Dedup" },
  { id: "Q2", group: "v01", zh: "事实更新与失效", en: "Conflict & Updates" },
  { id: "Q3", group: "v01", zh: "双时间轴回放", en: "Bi-Temporal Replay" },
  { id: "Q4", group: "v01", zh: "画像、视图与守卫", en: "Profile & Guardrails" },
  { id: "Q5", group: "v01", zh: "四档权限与擦除", en: "4-Tier Access & Wipe" },
  { id: "Q6", group: "v02", zh: "结构化槽位与事件", en: "Slots & Webhooks" },
  { id: "Q7", group: "v02", zh: "审批流与一键撤回", en: "Approvals & Retract" },
  { id: "Q8", group: "v02", zh: "透明模型代理", en: "Zero-Code Proxy" },
  { id: "Q9", group: "v03", zh: "实体轻图与精排", en: "Light Graph & Rerank" },
  { id: "Q10", group: "v03", zh: "同桶记忆归纳", en: "Dream Consolidation" },
  { id: "Q11", group: "v03", zh: "有界溯源问答", en: "Bounded Reflect" },
  { id: "Q12", group: "v03", zh: "日志卸载与视图", en: "Offload & Diagrams" },
  { id: "Q13", group: "v10", zh: "加密冷归档回填", en: "Encrypted Tiering" },
  { id: "Q14", group: "v10", zh: "被遗忘权签名证书", en: "Signed RTBF Certs" },
  { id: "Q15", group: "v10", zh: "四维配额与成本", en: "4D Quotas & Cost" },
  { id: "Q16", group: "v10", zh: "分布式缓存与锁", en: "Cache & Locks" },
  { id: "Q17", group: "v11", zh: "RAG 资源与 ACL Grep", en: "RAG & ACL Grep" },
  { id: "Q18", group: "v11", zh: "记忆演化与心智模型", en: "Evolution & Mental Models" },
  { id: "Q19", group: "v11", zh: "上下文压缩与空间密钥", en: "Compaction & Space Keys" },
  { id: "Q20", group: "v11", zh: "运维回滚、验签与追踪", en: "Ops, S3 Certs & OTLP" },
  { id: "Q21", group: "v12", zh: "多模态附件与 25 表 RTBF", en: "Multimodal & 25-Table RTBF" },
  { id: "Q22", group: "v12", zh: "游标账本、热监听与 Git 撤回", en: "Ledger, Watch, Git & Tombstone" },
  { id: "Q23", group: "v12", zh: "CloudEvents 与 GitHub/飞书同步", en: "CloudEvents, GitHub & Feishu" },
  { id: "Q24", group: "v12", zh: "8 面板控制台与 15 MCP 工具", en: "8-Panel Console & 15 MCP" },
];

const SNIPPETS = {
  agent: {
    zh: `请帮我检查或克隆 https://github.com/Frank-zhu2000/memohub，严格按照仓库根目录的 INSTALL.md 引导我完成本地安装、环境自检与接入验证。注意：绝不要在对话中索要或打印我的明文 API Key，让我自己在本地编辑 .env，并用 \`uv run memohub doctor --json\` 和 \`uv run memohub eval --diagnose --json\` 验证就绪。`,
    en: `Help me clone https://github.com/Frank-zhu2000/memohub if needed, then follow INSTALL.md to install, configure, and verify MemoHub locally. Do not ask me to paste plaintext API keys in chat or print .env—let me edit .env locally and verify readiness via \`uv run memohub doctor --json\` and \`uv run memohub eval --diagnose --json\`.`,
  },

  personal: `cp .env.example .env
uv sync --extra personal --extra dev
PYTHONUTF8=1 uv run memohub up --mode personal --with-mcp
# http://127.0.0.1:8765/console  (8-panel zero-build UI)`,

  sync: `PYTHONUTF8=1 uv run memohub watch "./notes" --space-id personal:owner
PYTHONUTF8=1 uv run memohub ingest-git "." --space-id personal:owner
PYTHONUTF8=1 uv run memohub sync --provider github --space-id team:eng --json
PYTHONUTF8=1 uv run memohub sync --provider feishu --space-id team:eng --json`,

  compose: `cp .env.example .env
docker compose --profile enterprise --profile mcp --profile proxy up -d --build
curl -s http://127.0.0.1:8765/health`,

  helm: `helm lint --strict charts/memohub
helm upgrade --install memohub charts/memohub \\
  --namespace memohub --create-namespace \\
  --set secrets.existingSecret=corp-memohub-secret`,

  mcp: `PYTHONUTF8=1 uv run memohub eval --diagnose --json
PYTHONUTF8=1 uv run memohub eval-memorybench --benchmark longmemeval --json
PYTHONUTF8=1 uv run memohub proxy --host 127.0.0.1 --port 8767`,
};

function readStored(key, fallback) {
  try {
    return localStorage.getItem(key) || fallback;
  } catch {
    return fallback;
  }
}

const state = {
  theme: readStored("memohub_site_theme", "light"),
  lang: readStored("memohub_site_lang", "zh"),
  preview: "acl",
  diagram: "arch",
  render: "interactive",
  consoleTab: "explore",
  group: "all",
  snippet: "agent",
};

function el(tag, className = "", text = "") {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== "") node.textContent = text;
  return node;
}

function applyTheme(theme) {
  state.theme = theme === "dark" ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", state.theme);
  try {
    localStorage.setItem("memohub_site_theme", state.theme);
  } catch {
    /* ignore */
  }
  updateThemeButton();
  updateDiagramView();
  updateConsoleTour();
}

function updateThemeButton() {
  const btn = document.getElementById("theme-toggle");
  if (!btn) return;
  const dict = I18N[state.lang];
  btn.textContent = state.theme === "dark" ? dict["btn.themeLight"] : dict["btn.themeDark"];
}

function applyLang(lang) {
  state.lang = lang === "en" ? "en" : "zh";
  document.documentElement.setAttribute("data-lang", state.lang);
  document.documentElement.setAttribute("lang", state.lang === "en" ? "en" : "zh-CN");
  try {
    localStorage.setItem("memohub_site_lang", state.lang);
  } catch {
    /* ignore */
  }

  const dict = I18N[state.lang];
  document.querySelectorAll("[data-i18n]").forEach((node) => {
    const key = node.getAttribute("data-i18n");
    if (key && Object.prototype.hasOwnProperty.call(dict, key)) {
      node.textContent = dict[key];
    }
  });

  const langBtn = document.getElementById("lang-toggle");
  if (langBtn) langBtn.textContent = state.lang === "zh" ? "EN" : "中文";

  updateThemeButton();
  renderPreview();
  updateConsoleTour();
  renderEcosystem();
  renderBenchmarks();
  renderSnippet();
}

function renderPreview() {
  const stage = document.getElementById("preview-stage");
  if (!stage) return;

  const spec = PREVIEW_PANELS[state.preview] || PREVIEW_PANELS.acl;
  const copy = spec[state.lang] || spec.zh;
  stage.replaceChildren();

  if (copy.rows) {
    for (const row of copy.rows) {
      const item = el("div", "pv-row");
      const main = el("div", "pv-main");
      main.append(el("span", "pv-label", row.label), el("span", "pv-sub", row.sub));
      item.append(main, el("span", `pv-status is-${row.tone}`, row.status));
      stage.append(item);
    }
  }

  if (copy.meters) {
    for (const m of copy.meters) {
      const wrap = el("div", "pv-meter-item");
      const head = el("div", "pv-meter-head");
      head.append(el("span", "pv-label", m.label), el("span", "pv-status", m.stat));
      const track = el("div", "pv-track");
      const fill = el("div", m.tone === "base" ? "pv-fill" : `pv-fill is-${m.tone}`);
      fill.style.width = `${m.pct}%`;
      track.append(fill);
      wrap.append(head, track);
      stage.append(wrap);
    }
  }
}

function updateDiagramView() {
  const frame = document.getElementById("diagram-frame");
  const svgWrap = document.getElementById("diagram-svg-wrap");
  const svgImg = document.getElementById("diagram-svg-img");
  const openLink = document.getElementById("diagram-open-link");
  if (!frame || !svgWrap || !svgImg || !openLink) return;

  const key = state.diagram === "dataflow" ? "dataflow" : "arch";
  const pageBase = DIAGRAM_PAGES[key];
  const embedSrc = `${pageBase}?present=1&theme=${state.theme}`;
  const fullHref = `${pageBase}?theme=${state.theme}`;
  const svgSrc = SVG_ASSETS[key][state.theme];

  if (frame.getAttribute("src") !== embedSrc) {
    frame.setAttribute("src", embedSrc);
  }
  svgImg.setAttribute("src", svgSrc);
  openLink.setAttribute("href", fullHref);

  if (state.render === "svg") {
    frame.classList.add("is-hidden");
    svgWrap.classList.remove("is-hidden");
  } else {
    svgWrap.classList.add("is-hidden");
    frame.classList.remove("is-hidden");
  }
}

function renderBenchmarks() {
  const grid = document.getElementById("bench-grid");
  if (!grid) return;
  grid.replaceChildren();

  const list =
    state.group === "all"
      ? BENCHMARKS
      : BENCHMARKS.filter((item) => item.group === state.group);

  for (const item of list) {
    const row = el("div", "bench-row");
    const left = el("div", "bench-left");
    left.append(
      el("span", "bench-id", item.id),
      el("span", "bench-name", state.lang === "en" ? item.en : item.zh)
    );
    row.append(left, el("span", "bench-score", "8/8"));
    grid.append(row);
  }
}

function updateConsoleTour() {
  const img = document.getElementById("console-tour-img");
  const cap = document.getElementById("console-tour-caption");
  const route = document.querySelector(".console-route");
  if (!img || !cap) return;

  const spec = CONSOLE_SHOTS[state.consoleTab] || CONSOLE_SHOTS.explore;
  const src = spec[state.theme] || spec.light;
  if (img.getAttribute("src") !== src) {
    img.setAttribute("src", src);
  }
  const dict = I18N[state.lang] || I18N.zh;
  cap.textContent = dict[spec.captionKey] || "";
  if (route) {
    route.textContent = spec.route;
  }
}

function renderEcosystem() {
  const grid = document.getElementById("eco-grid");
  if (!grid) return;
  grid.replaceChildren();

  for (const item of ECOSYSTEM_ITEMS) {
    const link = el("a", "eco-cell");
    link.setAttribute("href", item.href);
    if (item.href.startsWith("http")) {
      link.setAttribute("target", "_blank");
      link.setAttribute("rel", "noopener noreferrer");
    }
    const head = el("div", "eco-head");
    head.append(el("h3", "eco-name", item.name), el("span", "eco-tag", item.tag));
    const desc = el("p", "eco-desc", state.lang === "en" ? item.en : item.zh);
    link.append(head, desc);
    grid.append(link);
  }
}

function getActiveSnippetText() {
  const entry = SNIPPETS[state.snippet] || SNIPPETS.personal;
  if (typeof entry === "string") {
    return entry;
  }
  return entry[state.lang] || entry.zh;
}

function renderSnippet() {
  const codeEl = document.getElementById("quickstart-code");
  if (!codeEl) return;
  codeEl.textContent = getActiveSnippetText();
}

function bindControls() {
  const themeBtn = document.getElementById("theme-toggle");
  if (themeBtn) {
    themeBtn.addEventListener("click", () => {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });
  }

  const langBtn = document.getElementById("lang-toggle");
  if (langBtn) {
    langBtn.addEventListener("click", () => {
      applyLang(state.lang === "zh" ? "en" : "zh");
    });
  }

  document.querySelectorAll("[data-preview]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = btn.getAttribute("data-preview");
      if (!next) return;
      state.preview = next;
      document.querySelectorAll("[data-preview]").forEach((other) => {
        const active = other === btn;
        other.classList.toggle("is-active", active);
        other.setAttribute("aria-selected", active ? "true" : "false");
      });
      renderPreview();
    });
  });

  document.querySelectorAll("[data-diagram]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.getAttribute("data-diagram");
      if (!target) return;
      state.diagram = target;
      document.querySelectorAll("[data-diagram]").forEach((other) => {
        const active = other === btn;
        other.classList.toggle("is-active", active);
        other.setAttribute("aria-selected", active ? "true" : "false");
      });
      updateDiagramView();
    });
  });

  document.querySelectorAll("[data-render]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const mode = btn.getAttribute("data-render");
      if (!mode) return;
      state.render = mode;
      document.querySelectorAll("[data-render]").forEach((other) => {
        other.classList.toggle("is-active", other === btn);
      });
      updateDiagramView();
    });
  });

  document.querySelectorAll("[data-console]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.getAttribute("data-console");
      if (!target) return;
      state.consoleTab = target;
      document.querySelectorAll("[data-console]").forEach((other) => {
        const active = other === btn;
        other.classList.toggle("is-active", active);
        other.setAttribute("aria-selected", active ? "true" : "false");
      });
      updateConsoleTour();
    });
  });

  document.querySelectorAll("[data-group]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const grp = btn.getAttribute("data-group");
      if (!grp) return;
      state.group = grp;
      document.querySelectorAll("[data-group]").forEach((other) => {
        other.classList.toggle("is-active", other === btn);
      });
      renderBenchmarks();
    });
  });

  document.querySelectorAll("[data-snippet]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.getAttribute("data-snippet");
      if (!key) return;
      state.snippet = key;
      document.querySelectorAll("[data-snippet]").forEach((other) => {
        other.classList.toggle("is-active", other === btn);
      });
      renderSnippet();
    });
  });

  const copyBtn = document.getElementById("copy-code-btn");
  if (copyBtn) {
    copyBtn.addEventListener("click", async () => {
      const text = getActiveSnippetText();
      try {
        await navigator.clipboard.writeText(text);
        copyBtn.textContent = I18N[state.lang]["start.copied"];
        setTimeout(() => {
          copyBtn.textContent = I18N[state.lang]["start.copy"];
        }, 1600);
      } catch {
        /* ignore */
      }
    });
  }
}

bindControls();
applyTheme(state.theme);
applyLang(state.lang);
renderSnippet();

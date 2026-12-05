/* MemoHub Enterprise Showcase — Zero-CDN, Zero-XSS ES Module Client */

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
    name: "Codex CLI",
    tag: "Notify + MCP",
    zh: "原生 notify 回合捕获并配套标准 MCP 配置模板。",
    en: "Native turn-capture notify hook paired with ready-to-use MCP config.",
    href: "https://github.com/Frank-zhu2000/memohub/blob/main/plugins/codex/README.md",
  },
  {
    name: "OpenCode",
    tag: "ESM · Zero-Dep",
    zh: "零三方依赖原生 ESM 插件，纯 fetch 异步注入记忆上下文。",
    en: "Zero-dependency ESM plugin built on native fetch and AbortSignal timeouts.",
    href: "https://github.com/Frank-zhu2000/memohub/blob/main/plugins/opencode/README.md",
  },
  {
    name: "Agent Plugins 1.0",
    tag: "Portable · SKILL",
    zh: "跨 IDE / CLI 便携插件包，内置 Personal 与 Team 双模式模板。",
    en: "Portable multi-harness bundle shipping Personal stdio & Team HTTP configs.",
    href: "https://github.com/Frank-zhu2000/memohub/blob/main/packages/agent-plugin/README.md",
  },
  {
    name: "MCP Server",
    tag: "11 Tools",
    zh: "纯 HTTP 薄壳，覆盖 Recall、Reflect、槽位、审批与 RTBF 证书核验。",
    en: "11 thin-shell tools over stdio or Bearer-authenticated Streamable HTTP.",
    href: "https://github.com/Frank-zhu2000/memohub/blob/main/packages/agent-plugin/skills/memohub-memory/SKILL.md",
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
    name: "AgentScope Adapter",
    tag: "Python · Async/Sync",
    zh: "零重依赖独立适配器，支持异步与同步记忆读写接口。",
    en: "Standalone zero-heavy-dep adapter exposing async and sync memory calls.",
    href: "https://github.com/Frank-zhu2000/memohub/blob/main/src/memohub/adapters/agentscope.py",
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
    "hero.meta": "v1.0.0 · Apache-2.0",
    "hero.title": "让企业 AI 拥有可治理的记忆",
    "hero.subtitle": "一套内核，从个人本地到企业集群。权限清晰、全程可溯、随时可彻底遗忘。",
    "hero.ctaStart": "快速开始",
    "hero.ctaArch": "查看架构",
    "preview.tabAcl": "权限隔离",
    "preview.tabRtbf": "遗忘证明",
    "preview.tabQuota": "实时配额",
    "preview.tabReflect": "溯源问答",
    "kpi.eval": "企业基准测试",
    "kpi.zero": "越权泄露与擦除残留",
    "kpi.profile": "画像召回 P95",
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
    "dual.r1p": "SQLite · sqlite-vec · 本地全文索引",
    "dual.r1e": "PostgreSQL 16 · pgvector · 行级隔离",
    "dual.r2": "加速与限流",
    "dual.r2p": "进程内零依赖缓存与窗口限流",
    "dual.r2e": "Redis 7 热缓存 · 原子限流与分布式锁",
    "dual.r3": "归档与合规",
    "dual.r3p": "本地透明 Markdown · 全量级联擦除",
    "dual.r3e": "KMS 信封加密归档 · 毁钥擦除签名证书",
    "dual.r4": "接入方式",
    "dual.r4p": "Claude Code · Cursor · Codex · MCP",
    "dual.r4e": "REST · Web 控制台 · 透明代理 · Helm",
    "ent.title": "企业级治理",
    "ent.m1Title": "冷热分层与加密归档",
    "ent.m1Desc": "热数据毫秒响应，历史原稿自动信封加密沉降对象存储，按需透明解密回读。",
    "ent.m2Title": "可验证被遗忘权",
    "ent.m2Desc": "擦除前零副作用预演影响，销毁主体密钥并回扫零残留，签发防篡改合规证书。",
    "ent.m3Title": "四维配额与成本透明",
    "ent.m3Desc": "按租户实时管控并发、用量与存储上限，自动归集各类模型开销并暴露监控指标。",
    "ent.m4Title": "零构建治理控制台",
    "ent.m4Desc": "内置独立 Web 后台并支持宿主嵌入，统一管理空间检索、团队审批、权限与审计。",
    "tour.title": "治理控制台",
    "tour.tabExplore": "检索溯源",
    "tour.tabReviews": "团队审批",
    "tour.tabErasure": "遗忘证书",
    "tour.tabQuotas": "配额成本",
    "tour.capExplore": "按 mem:// 分层渐进浏览、混合向量与中文 BM25 召回，以及带编号引用的 Reflect 溯源问答。",
    "tour.capReviews": "配置空间级审批策略，待审提案与主检索隔离零污染，支持逐条批准、拒绝与 CAS 一键撤回。",
    "tour.capErasure": "执行前零副作用预演全库与冷存影响，擦除并销毁主体 DEK 后签发防篡改 HMAC-SHA256 证书。",
    "tour.capQuotas": "四维实时租户配额进度监控、零 PII Prometheus 指标与五类模型操作成本台账。",
    "eco.title": "多端生态",
    "bench.title": "全链路验证",
    "bench.filterAll": "全部",
    "bench.filterV01": "核心",
    "bench.filterV02": "治理",
    "bench.filterV03": "认知",
    "bench.filterV10": "企业",
    "start.title": "三分钟启动",
    "start.tabAgent": "Agent 安装",
    "start.tabPersonal": "单机",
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
    "nav.enterprise": "Governance",
    "nav.console": "Console",
    "nav.eco": "Integrations",
    "nav.bench": "Verification",
    "nav.start": "Deploy",
    "btn.themeLight": "Light",
    "btn.themeDark": "Dark",
    "hero.meta": "v1.0.0 · Apache-2.0",
    "hero.title": "Governable Memory for Enterprise AI",
    "hero.subtitle": "One core from local laptop to enterprise cluster—isolated by design, auditable by default, provably erasable.",
    "hero.ctaStart": "Get Started",
    "hero.ctaArch": "Architecture",
    "preview.tabAcl": "Access",
    "preview.tabRtbf": "Erasure",
    "preview.tabQuota": "Quotas",
    "preview.tabReflect": "Reflect",
    "kpi.eval": "Enterprise Benchmarks",
    "kpi.zero": "Leakage & Residue",
    "kpi.profile": "Profile Recall P95",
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
    "dual.r1p": "SQLite · sqlite-vec · Full-Text",
    "dual.r1e": "PostgreSQL 16 · pgvector · Row Isolation",
    "dual.r2": "Cache & Locking",
    "dual.r2p": "Zero-dependency in-process cache",
    "dual.r2e": "Redis 7 · Atomic QPS & distributed locks",
    "dual.r3": "Compliance",
    "dual.r3p": "Readable Markdown · Cascade erasure",
    "dual.r3e": "KMS encrypted archive · Signed RTBF certs",
    "dual.r4": "Integration",
    "dual.r4p": "Claude Code · Cursor · Codex · MCP",
    "dual.r4e": "REST · Web Console · LLM Proxy · Helm",
    "ent.title": "Enterprise Governance",
    "ent.m1Title": "Encrypted Hot-Cold Tiering",
    "ent.m1Desc": "Serve active memory in milliseconds while envelope-encrypting cold sources to object storage with seamless rehydration.",
    "ent.m2Title": "Provable Right to Be Forgotten",
    "ent.m2Desc": "Preview full storage impact before erasing, shred per-subject keys, verify zero residue, and issue signed certificates.",
    "ent.m3Title": "Real-Time Quotas & FinOps",
    "ent.m3Desc": "Enforce per-tenant QPS, token budgets, item limits, and storage caps alongside itemized model cost tracking.",
    "ent.m4Title": "Built-In Governance Console",
    "ent.m4Desc": "Zero-build admin interface ready for standalone or embedded use across search, approvals, access, and audits.",
    "tour.title": "Governance Console",
    "tour.tabExplore": "Recall & Reflect",
    "tour.tabReviews": "Approvals",
    "tour.tabErasure": "Signed RTBF",
    "tour.tabQuotas": "Quotas & Cost",
    "tour.capExplore": "Drill down mem:// tiers, run hybrid vector + BM25 + graph recall, and answer via read-only Reflect citations.",
    "tour.capReviews": "Gate shared spaces with review policies, isolate pending drafts, and approve, reject, or CAS-retract entries.",
    "tour.capErasure": "Run zero-side-effect dry-run impact scans, shred subject DEKs, and verify tamper-evident HMAC-SHA256 certificates.",
    "tour.capQuotas": "Monitor 4D tenant quotas in real time alongside zero-PII Prometheus metrics and 5-operation USD cost ledgers.",
    "eco.title": "Integrations",
    "bench.title": "Verified Coverage",
    "bench.filterAll": "All",
    "bench.filterV01": "Core",
    "bench.filterV02": "Policy",
    "bench.filterV03": "Cognition",
    "bench.filterV10": "Enterprise",
    "start.title": "Deploy in Minutes",
    "start.tabAgent": "Agent Setup",
    "start.tabPersonal": "Local",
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
        { label: "受限路径", sub: "按 URI 前缀精细授权，数据库行级兜底", status: "0 leakage", tone: "ok" },
      ],
    },
    en: {
      rows: [
        { label: "Private Scope", sub: "Owner only—blocked even for tenant admins", status: "private", tone: "danger" },
        { label: "Agent Scope", sub: "Isolated to the calling agent identity", status: "agent", tone: "accent" },
        { label: "Team Space", sub: "Authorized members & approved records", status: "team", tone: "ok" },
        { label: "Restricted Prefix", sub: "Fine-grained URI grants backed by RLS", status: "0 leakage", tone: "ok" },
      ],
    },
  },
  rtbf: {
    zh: {
      rows: [
        { label: "影响预演", sub: "擦除前零副作用盘点全部表与冷存对象", status: "dry_run", tone: "accent" },
        { label: "密钥销毁", sub: "覆写并毁弃主体独立加密密钥，密文永久不可读", status: "410 Gone", tone: "danger" },
        { label: "独立回扫", sub: "数据库、缓存、对象存储与本地视图二次复检", status: "0 residue", tone: "ok" },
        { label: "合规证明", sub: "审计台账零明文 PII，签发防篡改校验凭证", status: "Verified", tone: "ok" },
      ],
    },
    en: {
      rows: [
        { label: "Impact Preview", sub: "Inspect all affected records with zero side effects", status: "dry_run", tone: "accent" },
        { label: "Key Shredding", sub: "Destroy per-subject DEK so cold ciphertext stays unreadable", status: "410 Gone", tone: "danger" },
        { label: "Zero-Residue Scan", sub: "Independent sweep across DB, cache, S3, and files", status: "0 residue", tone: "ok" },
        { label: "Signed Certificate", sub: "Zero-PII audit log with tamper-evident verification", status: "Verified", tone: "ok" },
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
  reflect: {
    zh: {
      rows: [
        { label: "高频画像直出", sub: "稳定偏好与上下文无需重检", status: "0.49 ms", tone: "ok" },
        { label: "混合召回与轻图", sub: "向量、中文全文与关系图谱联合重排", status: "3.49 ms", tone: "accent" },
        { label: "双时间轴回放", sub: "支持任意历史时刻精准还原有效事实", status: "as_of", tone: "ok" },
        { label: "有界溯源问答", sub: "按需解密回读原稿并附带防幻觉编号引用", status: "≤ 3 hops", tone: "ok" },
      ],
    },
    en: {
      rows: [
        { label: "Profile Fast Path", sub: "Instant context without full retrieval", status: "0.49 ms", tone: "ok" },
        { label: "Hybrid + Graph", sub: "Vector, full-text, and relational expansion", status: "3.49 ms", tone: "accent" },
        { label: "Bi-Temporal Replay", sub: "Query exact truth as of any historical timestamp", status: "as_of", tone: "ok" },
        { label: "Bounded Reflect", sub: "Read-only synthesis with verified source citations", status: "≤ 3 hops", tone: "ok" },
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
];

const SNIPPETS = {
  agent: {
    zh: `请帮我检查或克隆 https://github.com/Frank-zhu2000/memohub，严格按照仓库根目录的 INSTALL.md 引导我完成本地安装、环境自检与接入验证。注意：绝不要在对话中索要或打印我的明文 API Key，让我自己在本地编辑 .env，并用 \`uv run memohub doctor --json\` 和 \`uv run memohub eval --json\` 验证就绪。`,
    en: `Help me clone https://github.com/Frank-zhu2000/memohub if needed, then follow INSTALL.md to install, configure, and verify MemoHub locally. Do not ask me to paste plaintext API keys in chat or print .env—let me edit .env locally and verify readiness via \`uv run memohub doctor --json\` and \`uv run memohub eval --json\`.`,
  },

  personal: `cp .env.example .env
uv sync --extra personal --extra dev
PYTHONUTF8=1 uv run memohub up --mode personal --with-mcp
# http://127.0.0.1:8765/console`,

  compose: `cp .env.example .env
docker compose --profile enterprise --profile mcp --profile proxy up -d --build
curl -s http://127.0.0.1:8765/health`,

  helm: `helm lint --strict charts/memohub
helm upgrade --install memohub charts/memohub \\
  --namespace memohub --create-namespace \\
  --set secrets.existingSecret=corp-memohub-secret`,

  mcp: `PYTHONUTF8=1 uv run memohub eval --json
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

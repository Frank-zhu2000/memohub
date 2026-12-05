const I18N = {
  zh: {
    "nav.arch": "交互架构图",
    "nav.dual": "同核双模",
    "nav.enterprise": "企业能力",
    "nav.bench": "评测基准",
    "nav.start": "快速上手",
    "btn.themeLight": "浅色",
    "btn.themeDark": "深色",
    "hero.badgeRelease": "v1.0.0 正式发版",
    "hero.badgeEval": "128 / 128 Q1–Q16 全绿",
    "hero.titleLead": "统一可治理的 ",
    "hero.titleAccent": "AI Agent 记忆中台",
    "hero.subtitle":
      "同核双模（Personal 零外置依赖 SQLite ↔ Team/Enterprise PostgreSQL 16 16 表 FORCE RLS）·「1 厚内核 + 4 薄壳」零侵染接入 · DB 唯一真相源 + mem:// 可读投影 · 可验证被遗忘权签名证书与四维实时配额治理。",
    "hero.ctaStart": "3 分钟快速上手",
    "hero.ctaArch": "探索交互架构图",
    "hero.ctaReport": "查看 v1.0.0 验收报告 →",
    "kpi.eval": "Q1–Q16 双语企业基准",
    "kpi.acl": "跨租户 / ACL 越权泄露",
    "kpi.erasure": "13 表+S3+MD 擦除残留",
    "kpi.profile": "画像快路径 P95 延迟",
    "kpi.recall": "混合召回+轻图 P95 延迟",
    "kpi.tests": "Pytest 全绿 (-W error)",
    "arch.kicker": "ARCHITECTURE · 源码实证交互图谱",
    "arch.title": "「1 厚内核 + 4 薄壳」全景架构与可验证治理链路",
    "arch.desc":
      "两张架构图均由 Archify 基于 v1.0.0 真实源码（共 37 处精确文件行号引用）自动校验与浏览器渲染验收。点击全景图中的 MemoHubEngine 或安全守卫节点可直接下钻至数据流图。",
    "arch.tabOverview": "① 系统全景分层架构",
    "arch.tabFlow": "② 写入 · 检索 · 治理与 RTBF 链路",
    "arch.modeInteractive": "交互探索",
    "arch.modeSvg": "高清矢量 SVG",
    "arch.openFull": "全屏打开 ↗",
    "arch.note1":
      "薄壳边界由 tests/test_thin_shell_boundaries.py AST 静态门禁强制守护，零 memohub.core / DB / Redis 越权导入。",
    "arch.note2":
      "交互模式下支持缩略缩放、Guided Views 视图聚焦、Semantic Passport 节点源码直链 GitHub 精确行号。",
    "dual.kicker": "SINGLE CORE, DUAL PROFILE",
    "dual.title": "同一套 Python 内核，无缝跨越个人单机与企业集群",
    "dual.desc":
      "拒绝为个人工具和企业中台维护两套代码。仅通过环境变量与可插拔适配器切换运行档位，63 个 StorageRepository 抽象方法双库 100% 契约对称。",
    "dual.personalTitle": "个人单进程 · 零外置依赖",
    "dual.personalDesc":
      "一条命令拉起本地全功能记忆中台，无需安装 PostgreSQL、Redis 或 Docker，所有记忆同步可读 Markdown。",
    "dual.teamTitle": "云原生多租户 · 企业可治理",
    "dual.teamDesc":
      "面向团队协作与企业 Agent Infra 的生产级底座，数据层强制租户行级安全隔离、冷热分层与合规证明。",
    "dual.rowStorage": "存储与向量",
    "dual.rowFts": "中文全文检索",
    "dual.rowCache": "缓存与限流",
    "dual.rowView": "透明可读投影",
    "dual.rowAccess": "原生接入方式",
    "dual.rowArchive": "冷归档与合规",
    "dual.rowDeploy": "云原生交付",
    "ent.kicker": "v1.0.0 ENTERPRISE CAPABILITIES",
    "ent.title": "四项生产级企业治理能力，零重依赖净室自研",
    "ent.desc":
      "不引入 Neo4j/FalkorDB 图库、不绑 boto3 阻塞 SDK、不引入 Bitnami 远程 subchart、不给 Dockerfile 增加 Node 打包链。",
    "ent.m1Title": "Redis 热分层 + KMS 信封加密 S3 冷归档",
    "ent.m1Desc":
      "每个主体独立 DEK 经 Local/HTTP KmsProvider 信封加密，原生异步 httpx AWS SigV4 写入 S3/MinIO/COS 密文（AES-256-GCM）。DB 始终保持唯一真相源，L2 溯源、refs/*.md 与 Reflect Hop-3 透明解密回填。",
    "ent.m2Title": "可验证被遗忘权（RTBF）与防篡改签名证书",
    "ent.m2Desc":
      "支持 dry_run 零副作用影响预演；正式擦除清理全表 + Redis + S3 + MD 并覆写销毁主体 DEK（Crypto-Shredding），执行独立零残留回扫后签发 HMAC-SHA256 DeletionCertificate，审计表零明文 subject_id。",
    "ent.m3Title": "四维实时配额 429、五类成本台账与生产 Helm Chart",
    "ent.m3Desc":
      "按租户实时硬拦截 max_qps（Redis Lua 滑动窗口）、monthly_token_budget、max_active_memories 与 UTF-8 max_storage_bytes（返回 HTTP 429 + Retry-After）；自动记录五类模型 Token/USD 成本，配套受鉴权零 PII /metrics 与自包含 Helm Chart。",
    "ent.m4Title": "FastAPI /console 零构建第 4 薄壳与全端接入矩阵",
    "ent.m4Desc":
      "内置零构建依赖 6 面板 Web 治理台（探索/Reflect、审批队列、槽位与四档 ACL、实体轻图 SVG/Mermaid、RTBF 证书核验、配额与成本看板），支持 ?embed=1 宿主嵌入、严格 CSP 防 XSS 与 AST 边界门禁。",
    "bench.kicker": "VERIFIED BENCHMARKS & LIVE CLOUD PROOF",
    "bench.title": "128 题 Q1–Q16 双语企业基准与云端全栈真机实测",
    "bench.desc":
      "每一项指标均来自 v1.0.0 真实运行记录：4 套离线基准（128 / 96 / 64 / 40）全部 100% 通过，同步完成 memohub-cloud 真机 PostgreSQL 16 + Redis 7.0.10 + MinIO + Docker 全栈验证。",
    "bench.filterAll": "全部 16 类 (128/128)",
    "bench.filterV01": "核心底座 Q1–Q5",
    "bench.filterV02": "治理与代理 Q6–Q8",
    "bench.filterV03": "认知与卸载 Q9–Q12",
    "bench.filterV10": "v1.0 企业级 Q13–Q16",
    "cloud.pg": "16 表 FORCE RLS 非超管契约 PASSED (5.08s)",
    "cloud.stack": "Lua QPS 429 · AES-256-GCM 归档 · RTBF 零残留",
    "cloud.ci": "helm lint --strict + 3-profile template + Docker 1.0.0 全绿",
    "start.kicker": "QUICK START",
    "start.title": "3 分钟启动 MemoHub，开箱体验 /console 与 MCP",
    "start.desc":
      "根据场景自由选择零依赖单机、Enterprise Docker Compose、Kubernetes Helm Chart 或 Claude Code / Cursor 原生接入。",
    "start.tabPersonal": "Personal 零依赖",
    "start.tabCompose": "Enterprise Compose",
    "start.tabHelm": "Kubernetes Helm",
    "start.tabMcp": "评测与 MCP / Proxy",
    "start.copy": "复制命令",
    "start.copied": "已复制 ✓",
    "footer.desc": "Apache-2.0 开源协议 · 18 / 18 OpenSpec 严格规范 · 42 路径 / 51 操作 OpenAPI 3.1.0",
    "footer.arch": "全景架构图",
    "footer.flow": "核心数据流图",
    "footer.report": "v1.0.0 报告"
  },
  en: {
    "nav.arch": "Architecture",
    "nav.dual": "Dual Profile",
    "nav.enterprise": "Enterprise",
    "nav.bench": "Benchmarks",
    "nav.start": "Quick Start",
    "btn.themeLight": "Light",
    "btn.themeDark": "Dark",
    "hero.badgeRelease": "v1.0.0 General Availability",
    "hero.badgeEval": "128 / 128 Q1–Q16 Pass",
    "hero.titleLead": "Unified Governable Memory Platform for ",
    "hero.titleAccent": "AI Agents",
    "hero.subtitle":
      "Single Core, Dual Profile (Zero-Dependency SQLite ↔ PostgreSQL 16 16-Table FORCE RLS) · 1 Thick Core + 4 Thin Shells · DB Source-of-Truth + mem:// Views · Verifiable RTBF Certificates & 4D Real-Time Quotas.",
    "hero.ctaStart": "Quick Start in 3 Min",
    "hero.ctaArch": "Explore Architecture",
    "hero.ctaReport": "Read v1.0.0 Release Report →",
    "kpi.eval": "Q1–Q16 Bilingual Benchmark",
    "kpi.acl": "Cross-Tenant / ACL Leakage",
    "kpi.erasure": "Post-Erasure Residue",
    "kpi.profile": "Profile Fast-Path P95",
    "kpi.recall": "Hybrid Recall + Graph P95",
    "kpi.tests": "Pytest Suite (-W error)",
    "arch.kicker": "ARCHITECTURE · SOURCE-BACKED INTERACTIVE DIAGRAMS",
    "arch.title": "1 Thick Core + 4 Thin Shells & Verifiable Governance Flow",
    "arch.desc":
      "Both diagrams are generated and browser-validated by Archify directly from v1.0.0 source code (37 verified file:line citations). Click MemoHubEngine or Guard nodes to drill down into the dataflow.",
    "arch.tabOverview": "1. System Architecture",
    "arch.tabFlow": "2. Write · Recall · Governance & RTBF Flow",
    "arch.modeInteractive": "Interactive Viewer",
    "arch.modeSvg": "Crisp Vector SVG",
    "arch.openFull": "Fullscreen ↗",
    "arch.note1":
      "Thin-shell isolation is enforced by AST static gates (tests/test_thin_shell_boundaries.py): zero core, DB, or Redis imports.",
    "arch.note2":
      "Interactive mode supports pan/zoom, Guided Views, and Semantic Passport source links straight to exact GitHub lines.",
    "dual.kicker": "SINGLE CORE, DUAL PROFILE",
    "dual.title": "One Python Core, Scaling from Local Laptop to Enterprise K8s",
    "dual.desc":
      "Never maintain two codebases for personal vs. enterprise. Switch profiles via environment variables with 63 symmetric StorageRepository methods.",
    "dual.personalTitle": "Personal Single-Process · Zero External Deps",
    "dual.personalDesc":
      "Boot a full governable memory hub with one command—no Postgres, Redis, or Docker required—with transparent local Markdown projections.",
    "dual.teamTitle": "Cloud-Native Multi-Tenant · Enterprise Governance",
    "dual.teamDesc":
      "Production-ready multi-tenant foundation with PostgreSQL 16 FORCE RLS, pluggable Redis/S3 tiering, and cryptographic compliance proofs.",
    "dual.rowStorage": "Storage & Vectors",
    "dual.rowFts": "Chinese Full-Text",
    "dual.rowCache": "Cache & Rate Limit",
    "dual.rowView": "Readable Projection",
    "dual.rowAccess": "Native Harnesses",
    "dual.rowArchive": "Archive & Compliance",
    "dual.rowDeploy": "Cloud-Native Deploy",
    "ent.kicker": "v1.0.0 ENTERPRISE CAPABILITIES",
    "ent.title": "Four Production Governance Pillars, Clean-Room Built",
    "ent.desc":
      "Zero Neo4j/FalkorDB graph databases, zero blocking boto3 SDK, zero remote Bitnami subcharts, and zero Node build stages in Docker.",
    "ent.m1Title": "Pluggable Redis Tier + KMS Envelope S3 Cold Archive",
    "ent.m1Desc":
      "Per-subject DEKs wrapped by Local or HTTP KmsProvider encrypt L0 sources (AES-256-GCM) to S3/MinIO/COS via pure async httpx AWS SigV4 with transparent L2, refs/*.md, and Reflect Hop-3 rehydration.",
    "ent.m2Title": "Verifiable Right-to-be-Forgotten & Signed Certificates",
    "ent.m2Desc":
      "Zero-side-effect dry_run impact preview; real erasure wipes DB, Redis, S3, and Markdown plus DEK Crypto-Shredding, runs independent zero-residue post-scan, and signs HMAC-SHA256 DeletionCertificates with zero plaintext PII.",
    "ent.m3Title": "4D Quotas (429), 5-Op Cost Ledger & Zero-Subchart Helm",
    "ent.m3Desc":
      "Real-time enforcement of max_qps (atomic Redis Lua), monthly_token_budget, max_active_memories, and UTF-8 max_storage_bytes (HTTP 429 + Retry-After), automatic 5-op Token/USD ledger, auth-gated zero-PII /metrics, and self-contained Helm Chart.",
    "ent.m4Title": "FastAPI /console Zero-Build 4th Thin Shell & Multi-Harness",
    "ent.m4Desc":
      "Built-in zero-build 6-panel Governance Console (Explore/Reflect, Review Queue, Slots & 4-Tier ACL, Light-Graph SVG/Mermaid, RTBF Verification, Quota/Cost Dashboard) with ?embed=1, strict CSP/XSS hardening, and AST gates.",
    "bench.kicker": "VERIFIED BENCHMARKS & LIVE CLOUD PROOF",
    "bench.title": "128-Case Q1–Q16 Bilingual Benchmark & Full-Stack Cloud Proof",
    "bench.desc":
      "Every metric is measured verbatim on v1.0.0: 100% pass across all 4 offline benchmarks (128 / 96 / 64 / 40) plus live memohub-cloud acceptance on PG16 + Redis 7.0.10 + MinIO + Team Docker.",
    "bench.filterAll": "All 16 Categories (128/128)",
    "bench.filterV01": "Core Q1–Q5",
    "bench.filterV02": "Governance & Proxy Q6–Q8",
    "bench.filterV03": "Cognition & Offload Q9–Q12",
    "bench.filterV10": "v1.0 Enterprise Q13–Q16",
    "cloud.pg": "16-Table FORCE RLS Non-Superuser Contract PASSED (5.08s)",
    "cloud.stack": "Redis Lua QPS 429 · AES-256-GCM Archive · RTBF Zero-Residue",
    "cloud.ci": "helm lint --strict + 3-profile template + Docker 1.0.0 Green",
    "start.kicker": "QUICK START",
    "start.title": "Launch MemoHub in 3 Minutes — /console & MCP Ready",
    "start.desc":
      "Run locally with zero external dependencies, boot the Enterprise Compose stack, deploy on Kubernetes via Helm, or run the 128-case benchmark.",
    "start.tabPersonal": "Personal Zero-Dep",
    "start.tabCompose": "Enterprise Compose",
    "start.tabHelm": "Kubernetes Helm",
    "start.tabMcp": "Benchmark & MCP / Proxy",
    "start.copy": "Copy",
    "start.copied": "Copied ✓",
    "footer.desc": "Apache-2.0 License · 18 / 18 Strict OpenSpec · 42 Paths / 51 Operations OpenAPI 3.1.0",
    "footer.arch": "System Architecture",
    "footer.flow": "Core Dataflow",
    "footer.report": "v1.0.0 Report"
  }
};

const BENCHMARKS = [
  { id: "Q1", group: "v01", zh: "偏好记忆与去重", en: "Preferences & Dedup", zhDesc: "长期偏好、L0+L1 MD5 去重与 proof_count 强化", enDesc: "Long-term preferences, L0+L1 MD5 dedup & proof reinforcement" },
  { id: "Q2", group: "v01", zh: "事实更新与失效", en: "Conflict & Updates", zhDesc: "多实体变更触发旧事实自动 invalidated 与修订史", enDesc: "Automatic invalidation of superseded facts & revision trails" },
  { id: "Q3", group: "v01", zh: "双时间轴回放", en: "Bi-Temporal Replay", zhDesc: "as_of 半开区间 [valid_from, valid_to) 历史检索", enDesc: "Exact as_of historical recall & URI browse replay" },
  { id: "Q4", group: "v01", zh: "画像 / URI / 守卫", en: "Profile / URI / Guard", zhDesc: "双层画像、mem:// L0-L2、PII 脱敏与注入拦截", enDesc: "Dual UserProfile, mem:// tiers, 45+ PII rules & injection block" },
  { id: "Q5", group: "v01", zh: "四档 ACL 与擦除", en: "4-Tier ACL & Erasure", zhDesc: "private/agent/team/restricted 零越权与全表擦除", enDesc: "SQL-pushed 4-tier ACL isolation & zero-residue erasure" },
  { id: "Q6", group: "v02", zh: "槽位与签名事件", en: "Slots & HMAC Events", zhDesc: "CAS 乐观锁 409、四档槽位 ACL 与幂等业务事件", enDesc: "CAS 409 optimistic locking, slot ACL & HMAC webhook adapters" },
  { id: "Q7", group: "v02", zh: "审批流与一键撤回", en: "Review Queue & Retract", zhDesc: "review_policy 门禁、待审零污染与 CAS 撤回", enDesc: "Space review_policy gating, clean isolation & CAS retraction" },
  { id: "Q8", group: "v02", zh: "零代码 LLM Proxy", en: "Zero-Code LLM Proxy", zhDesc: "OpenAI/Anthropic SSE 透传、Fail-Open 与 SSRF 白名单", enDesc: "OpenAI/Anthropic SSE passthrough, Fail-Open & SSRF allowlist" },
  { id: "Q9", group: "v03", zh: "实体轻图与精排", en: "Light Graph & Rerank", zhDesc: "1–2 跳关系型轻图 ACL 下推与可选云端 Rerank", enDesc: "1–2 hop relational entity graph with SQL ACL & cloud Rerank" },
  { id: "Q10", group: "v03", zh: "同桶 Dream 归纳", en: "Dream Consolidation", zhDesc: "L2_observation 幂等归纳、衰减刷新与并发屏障", enDesc: "Same-bucket L2_observation synthesis & concurrency barriers" },
  { id: "Q11", group: "v03", zh: "有界 Reflect 问答", en: "Bounded Reflect Q&A", zhDesc: "≤3 跳只读下钻、1..M 防幻觉引用与隐私守卫", enDesc: "≤3-hop read-only Q&A with verified 1..M anti-hallucination citations" },
  { id: "Q12", group: "v03", zh: "日志卸载与 Mermaid", en: "Offload & Mermaid", zhDesc: "超长工具日志卸载 refs/*.md 与转义 Mermaid 图", enDesc: "Symbolic refs/*.md tool-log offloading & safe Mermaid export" },
  { id: "Q13", group: "v10", zh: "KMS/S3 冷归档回填", en: "Cold Archive & Rehydrate", zhDesc: "AES-256-GCM 密文归档、L2 透明回填、篡改 502 与毁钥 410", enDesc: "AES-256-GCM archive, transparent L2 rehydration, tamper 502 & 410" },
  { id: "Q14", group: "v10", zh: "RTBF 签名证书", en: "RTBF Signed Certs", zhDesc: "dry_run 预演、DEK 毁钥、回扫零残留与 HMAC 验签", enDesc: "dry_run preview, DEK shredding, zero-residue scan & HMAC verify" },
  { id: "Q15", group: "v10", zh: "四维配额与成本台账", en: "4D Quotas & Cost Ledger", zhDesc: "QPS/月 Token/记忆数/字节 429、五类记账与零 PII /metrics", enDesc: "4D HTTP 429 + Retry-After, 5-op USD ledger & zero-PII /metrics" },
  { id: "Q16", group: "v10", zh: "分布式缓存与锁", en: "Cache Isolation & Locks", zhDesc: "caller_scope 防串读、写后失效、无环主体锁与快速失败", enDesc: "caller_scope isolation, write invalidation & acyclic subject locks" }
];

const SNIPPETS = {
  personal: `# 1. Install dependencies (Python 3.12 + uv)
cp .env.example .env
uv sync --extra personal --extra dev

# 2. Check redacted readiness (zero plaintext secret output)
PYTHONUTF8=1 uv run memohub doctor --json

# 3. Boot single-process Personal Mode + /console Web UI + MCP
PYTHONUTF8=1 uv run memohub up --mode personal --with-mcp
# Open http://127.0.0.1:8765/console`,

  compose: `# Boot PostgreSQL 16 (pgvector + 16-table FORCE RLS) + Redis 7 + MinIO + API + MCP + Proxy
cp .env.example .env
# Fill MEMOHUB_API_KEY, MEMOHUB_LLM_API_KEY, MEMOHUB_EMBEDDING_API_KEY, MEMOHUB_KMS_MASTER_KEY
docker compose --profile enterprise --profile mcp --profile proxy up -d --build

# Verify live health & Web Governance Console
curl -s http://127.0.0.1:8765/health
# Open http://127.0.0.1:8765/console`,

  helm: `# Zero-external-subchart production Helm Chart (v1.0.0)
helm lint --strict charts/memohub

# Deploy with external managed PostgreSQL / Redis / S3 Secret
helm upgrade --install memohub charts/memohub \\
  --namespace memohub --create-namespace \\
  --set secrets.existingSecret=corp-memohub-secret \\
  --set api.autoscaling.enabled=true \\
  --set serviceMonitor.enabled=true \\
  --set networkPolicy.enabled=true`,

  mcp: `# Run the 128-case bilingual Q1–Q16 enterprise benchmark (offline CI mode)
PYTHONUTF8=1 uv run memohub eval --json

# Backward-compatibility regression (96 / 64 / 40)
PYTHONUTF8=1 uv run memohub eval --dataset evals/q1_q12_benchmark.json --json

# Start Zero-Code OpenAI/Anthropic Transparent LLM Proxy (:8767)
PYTHONUTF8=1 uv run memohub proxy --host 127.0.0.1 --port 8767`
};

const state = {
  theme: localStorage.getItem("memohub_site_theme") || "dark",
  lang: localStorage.getItem("memohub_site_lang") || "zh",
  diagram: "arch",
  render: "interactive",
  group: "all",
  snippet: "personal"
};

function applyTheme(theme) {
  state.theme = theme === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", state.theme);
  try { localStorage.setItem("memohub_site_theme", state.theme); } catch { /* noop */ }
  updateThemeButton();
  updateDiagramView();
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
  try { localStorage.setItem("memohub_site_lang", state.lang); } catch { /* noop */ }

  const dict = I18N[state.lang];
  document.querySelectorAll("[data-i18n]").forEach((el) => {
    const key = el.getAttribute("data-i18n");
    if (key && Object.prototype.hasOwnProperty.call(dict, key)) {
      el.textContent = dict[key];
    }
  });
  const langBtn = document.getElementById("lang-toggle");
  if (langBtn) langBtn.textContent = state.lang === "zh" ? "EN" : "中文";
  updateThemeButton();
  renderBenchmarks();
}

function updateDiagramView() {
  const frame = document.getElementById("diagram-frame");
  const svgWrap = document.getElementById("diagram-svg-wrap");
  const svgImg = document.getElementById("diagram-svg-img");
  const openLink = document.getElementById("diagram-open-link");
  if (!frame || !svgWrap || !svgImg || !openLink) return;

  const base = state.diagram === "dataflow" ? "memohub-dataflow" : "memohub-architecture";
  const htmlSrc = `diagrams/${base}.html`;
  const svgSrc = `assets/${base}-${state.theme}.svg`;

  if (frame.getAttribute("src") !== htmlSrc) {
    frame.setAttribute("src", htmlSrc);
  }
  svgImg.setAttribute("src", svgSrc);
  openLink.setAttribute("href", htmlSrc);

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

  const list = state.group === "all"
    ? BENCHMARKS
    : BENCHMARKS.filter((item) => item.group === state.group);

  for (const item of list) {
    const card = document.createElement("article");
    card.className = "bench-card";

    const top = document.createElement("div");
    top.className = "bench-top";

    const idEl = document.createElement("span");
    idEl.className = "bench-id";
    idEl.textContent = item.id;

    const scoreEl = document.createElement("span");
    scoreEl.className = "bench-score";
    scoreEl.textContent = "8 / 8 · 100%";

    top.append(idEl, scoreEl);

    const nameEl = document.createElement("div");
    nameEl.className = "bench-name";
    nameEl.textContent = state.lang === "en" ? item.en : item.zh;

    const descEl = document.createElement("div");
    descEl.className = "bench-desc";
    descEl.textContent = state.lang === "en" ? item.enDesc : item.zhDesc;

    card.append(top, nameEl, descEl);
    grid.appendChild(card);
  }
}

function renderSnippet() {
  const codeEl = document.getElementById("quickstart-code");
  if (!codeEl) return;
  codeEl.textContent = SNIPPETS[state.snippet] || SNIPPETS.personal;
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
      const text = SNIPPETS[state.snippet] || "";
      try {
        await navigator.clipboard.writeText(text);
        const dict = I18N[state.lang];
        copyBtn.textContent = dict["start.copied"];
        setTimeout(() => {
          copyBtn.textContent = I18N[state.lang]["start.copy"];
        }, 1600);
      } catch {
        /* ignore clipboard restrictions */
      }
    });
  }
}

bindControls();
applyTheme(state.theme);
applyLang(state.lang);
renderSnippet();

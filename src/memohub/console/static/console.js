/**
 * MemoHub Governance Console (4th Thin Shell) — Zero-Build ES Module Client
 *
 * Security & Architecture Invariants:
 * - 100% pure HTTP `/v1/*`, `/health`, and `/metrics` fetch calls.
 * - Zero external CDN URLs; Bearer token is stored exclusively in `sessionStorage`.
 * - Zero unsafe DOM sinks (all rendering uses `document.createElement`,
 *   `document.createElementNS`, `replaceChildren`, and `.textContent`).
 * - Every path segment is encoded with `encodeURIComponent`; every query string via `URLSearchParams`.
 */

const SESSION_KEYS = Object.freeze({
  token: "memohub.console.token",
  theme: "memohub.console.theme",
});

const API_ROUTES = Object.freeze({
  health: "/health",
  metrics: "/metrics",
  uriLs: "/v1/uri/ls",
  uriRead: "/v1/uri/read",
  recall: "/v1/spaces/{space_id}/recall",
  reflect: "/v1/spaces/{space_id}/reflect",
  archive: "/v1/spaces/{space_id}/archive",
  reviewsList: "/v1/spaces/{space_id}/reviews",
  reviewApprove: "/v1/spaces/{space_id}/reviews/{review_id}:approve",
  reviewReject: "/v1/spaces/{space_id}/reviews/{review_id}:reject",
  reviewCancel: "/v1/spaces/{space_id}/reviews/{review_id}:cancel",
  reviewRetract: "/v1/spaces/{space_id}/reviews/{review_id}:retract",
  spaceConfig: "/v1/spaces/{space_id}/config",
  slotsList: "/v1/spaces/{space_id}/slots",
  slotUpsert: "/v1/spaces/{space_id}/slots/{slot_key}",
  slotInvalidate: "/v1/spaces/{space_id}/slots/{slot_key}:invalidate",
  aclList: "/v1/spaces/{space_id}/acl",
  aclGrant: "/v1/spaces/{space_id}/acl",
  graph: "/v1/spaces/{space_id}/graph",
  erasureExecute: "/v1/subjects/{subject_id}/erasure",
  erasureRequests: "/v1/erasure-requests",
  erasureVerify: "/v1/erasure-requests/{request_id}:verify",
  tenantQuotas: "/v1/tenants/{tenant_id}/quotas",
  tenantUsage: "/v1/tenants/{tenant_id}/usage",
  memoryGet: "/v1/memories/{memory_id}",
  memoryPatch: "/v1/memories/{memory_id}",
  memoryRevisions: "/v1/memories/{memory_id}/revisions",
  memoryRollback: "/v1/memories/{memory_id}:rollback",
  reExtract: "/v1/spaces/{space_id}/re-extract",
  scopedKeys: "/v1/spaces/{space_id}/keys",
  scopedKeyRevoke: "/v1/spaces/{space_id}/keys/{key_id}",
  attachmentsList: "/v1/spaces/{space_id}/attachments",
  attachmentGet: "/v1/attachments/{attachment_id}",
  attachmentContent: "/v1/attachments/{attachment_id}/content",
  attachmentDelete: "/v1/attachments/{attachment_id}",
  attachmentReparse: "/v1/attachments/{attachment_id}:reparse",
  connectorsList: "/v1/spaces/{space_id}/connectors",
  connectorGet: "/v1/connectors/{connector_id}",
  connectorDelete: "/v1/connectors/{connector_id}",
  connectorCursors: "/v1/connectors/{connector_id}/cursors",
  connectorTombstone: "/v1/connectors/{connector_id}:tombstone",
});

const SAFE_RASTER_IMAGE_MIMES = Object.freeze(
  new Set(["image/png", "image/jpeg", "image/webp"])
);

function byId(id) {
  return document.getElementById(id);
}

function el(tag, className = "", text = "") {
  const node = document.createElement(tag);
  if (className) {
    node.className = className;
  }
  if (text !== "") {
    node.textContent = String(text);
  }
  return node;
}

function badge(text, tone = "muted") {
  return el("span", `badge badge-${tone}`, text);
}

function emptyRow(colspan, message) {
  const tr = document.createElement("tr");
  const td = el("td", "empty-cell", message);
  td.colSpan = colspan;
  tr.appendChild(td);
  return tr;
}

function formatBytes(bytes) {
  const num = Number(bytes || 0);
  if (!Number.isFinite(num) || num <= 0) {
    return "0 B";
  }
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = num;
  let idx = 0;
  while (value >= 1024 && idx < units.length - 1) {
    value /= 1024;
    idx += 1;
  }
  return `${idx === 0 ? Math.round(value) : value.toFixed(1)} ${units[idx]}`;
}

function formatCost(usd) {
  const num = Number(usd || 0);
  return `$${Number.isFinite(num) ? num.toFixed(6) : "0.000000"}`;
}

function shortId(value, maxLen = 16) {
  const text = String(value || "");
  if (text.length <= maxLen) {
    return text;
  }
  return `${text.slice(0, maxLen)}…`;
}

function statusTone(status) {
  switch (String(status || "").toLowerCase()) {
    case "ok":
    case "active":
    case "approved":
    case "completed":
    case "done":
    case "valid":
    case "verified":
      return "ok";
    case "pending":
    case "paused":
    case "degraded":
    case "restricted":
      return "warn";
    case "rejected":
    case "retracted":
    case "failed":
    case "error":
    case "tampered":
    case "invalidated":
      return "danger";
    case "team":
    case "agent":
    case "processing":
      return "info";
    default:
      return "muted";
  }
}

function formatShortTime(value) {
  if (!value) {
    return "—";
  }
  const text = String(value);
  return text.length >= 19 ? text.slice(0, 19).replace("T", " ") : text;
}

function normalizeMime(rawMime) {
  return String(rawMime || "").split(";")[0].trim().toLowerCase();
}

function readBlobAsSafeRasterDataUrl(blob, expectedMime) {
  return new Promise((resolve, reject) => {
    if (!SAFE_RASTER_IMAGE_MIMES.has(expectedMime)) {
      reject(new Error("Unsupported image preview MIME"));
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      const result = typeof reader.result === "string" ? reader.result : "";
      const commaIdx = result.indexOf(",");
      const prefix = commaIdx > 0 ? result.slice(0, commaIdx + 1).toLowerCase() : "";
      if (prefix !== `data:${expectedMime};base64,`) {
        reject(new Error("Rejected non-raster image preview payload"));
        return;
      }
      resolve(result);
    };
    reader.onerror = () => reject(new Error("Failed to read attachment preview blob"));
    reader.readAsDataURL(blob);
  });
}

function getContext() {
  return {
    token: byId("ctx-token").value.trim(),
    tenantId: byId("ctx-tenant").value.trim() || "local",
    userId: byId("ctx-user").value.trim() || "owner",
    agentId: byId("ctx-agent").value.trim() || "web-console",
    roles: byId("ctx-roles").value.trim() || "admin,owner",
    spaceId: byId("ctx-space").value.trim() || "personal:owner",
    subjectId: byId("ctx-subject").value.trim() || "owner",
  };
}

function buildPath(routeKey, pathParams = {}, query = {}) {
  const template = API_ROUTES[routeKey];
  if (!template) {
    throw new Error(`Unknown API route key: ${routeKey}`);
  }
  const resolved = template.replace(/\{([a-zA-Z0-9_]+)\}/g, (_match, key) => {
    const raw = pathParams[key];
    if (raw === undefined || raw === null || String(raw).trim() === "") {
      throw new Error(`Missing required path parameter: ${key}`);
    }
    return encodeURIComponent(String(raw).trim());
  });

  const params = new URLSearchParams();
  for (const [key, val] of Object.entries(query)) {
    if (val !== undefined && val !== null && String(val).trim() !== "") {
      params.set(key, String(val).trim());
    }
  }
  const qs = params.toString();
  return qs ? `${resolved}?${qs}` : resolved;
}

class ApiError extends Error {
  constructor(message) {
    super(message);
    this.name = "ApiError";
  }
}

function runAction(fn) {
  Promise.resolve()
    .then(fn)
    .catch((err) => {
      if (!(err instanceof ApiError)) {
        setStatus(err?.message || "Unexpected console error", "danger");
      }
    });
}

function setStatus(message, tone = "info") {
  const banner = byId("status-banner");
  banner.hidden = false;
  banner.dataset.tone = tone;
  banner.textContent = message;
}

async function apiRequest(method, routeKey, options = {}) {
  const {
    pathParams = {},
    query = {},
    body = undefined,
    formData = null,
    acceptText = false,
    acceptBlob = false,
  } = options;
  const ctx = getContext();
  const url = buildPath(routeKey, pathParams, query);
  const headers = {
    "X-Tenant-Id": ctx.tenantId,
    "X-User-Id": ctx.userId,
    "X-Agent-Id": ctx.agentId,
    "X-Roles": ctx.roles,
  };
  if (ctx.token) {
    headers.Authorization = `Bearer ${ctx.token}`;
  }
  const init = {
    method,
    headers,
    credentials: "same-origin",
  };
  if (formData instanceof FormData) {
    init.body = formData;
  } else if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }

  const t0 = performance.now();
  const response = await fetch(url, init);
  const elapsedMs = Math.round(performance.now() - t0);
  const contentType = response.headers.get("content-type") || "";
  const isJson = contentType.includes("application/json");

  if (!response.ok) {
    const payload = isJson ? await response.json() : await response.text();
    let detail = typeof payload === "string" ? payload : payload?.detail || response.statusText;
    if (response.status === 401) {
      setContextDrawerOpen(true);
      byId("ctx-token").focus();
      setStatus(`401 Unauthorized — 请在上方会话上下文中填写有效的 Bearer Token`, "danger");
    } else if (response.status === 429) {
      const retryAfter = response.headers.get("Retry-After") || payload?.retry_after_s || "?";
      const dim = payload?.quota_dimension ? ` [${payload.quota_dimension}]` : "";
      detail = `429 Quota Exceeded${dim} (Retry-After: ${retryAfter}s) — ${detail}`;
      setStatus(detail, "warn");
    } else if (response.status === 409 && isJson) {
      detail = `409 CAS Conflict (expected=${payload.expected_version}, actual=${payload.actual_version}) — ${detail}`;
      setStatus(detail, "warn");
    } else {
      setStatus(`${method} ${url} -> HTTP ${response.status}: ${detail}`, "danger");
    }
    throw new ApiError(detail);
  }

  setStatus(`${method} ${url} -> ${response.status} (${elapsedMs} ms)`, "ok");
  if (acceptBlob) {
    const blob = await response.blob();
    return { blob, contentType };
  }
  const payload = isJson ? await response.json() : await response.text();
  if (acceptText) {
    return typeof payload === "string" ? payload : JSON.stringify(payload, null, 2);
  }
  return payload;
}

function makeKpiCard(label, value) {
  const card = el("div", "kpi-card");
  card.append(el("span", "kpi-label", label), el("span", "kpi-value", value));
  return card;
}

function parseOptionalInt(inputId) {
  const raw = byId(inputId).value.trim();
  if (!raw) {
    return null;
  }
  const parsed = Number.parseInt(raw, 10);
  return Number.isNaN(parsed) ? null : parsed;
}

function parseSlotValue(rawText, valueType) {
  const trimmed = rawText.trim();
  if (valueType === "string") {
    return rawText;
  }
  if (valueType === "integer") {
    const parsed = Number.parseInt(trimmed, 10);
    if (Number.isNaN(parsed)) {
      throw new Error("slot value must be a valid integer");
    }
    return parsed;
  }
  if (valueType === "number") {
    const parsed = Number(trimmed);
    if (Number.isNaN(parsed)) {
      throw new Error("slot value must be a valid number");
    }
    return parsed;
  }
  if (valueType === "boolean") {
    if (trimmed === "true") {
      return true;
    }
    if (trimmed === "false") {
      return false;
    }
    throw new Error("slot value must be 'true' or 'false'");
  }
  try {
    return JSON.parse(rawText);
  } catch {
    return rawText;
  }
}

/* ============================================================================
 * Theme, SessionStorage Token & Navigation
 * ========================================================================== */

function setContextDrawerOpen(open) {
  const drawer = byId("context-drawer");
  const toggleBtn = byId("btn-context-toggle");
  const embedToggleBtn = byId("btn-context-toggle-embed");
  drawer.hidden = !open;
  toggleBtn.setAttribute("aria-expanded", open ? "true" : "false");
  embedToggleBtn.setAttribute("aria-expanded", open ? "true" : "false");
}

function syncContextSummary() {
  const ctx = getContext();
  byId("ctx-summary-tenant").textContent = ctx.tenantId;
  byId("ctx-summary-space").textContent = ctx.spaceId;
  byId("ctx-summary-embed").textContent = `${ctx.tenantId} · ${ctx.spaceId}`;
  const authTag = byId("ctx-summary-auth");
  authTag.hidden = !ctx.token;
}

function syncThemeButtons() {
  const isDark = document.documentElement.dataset.theme === "dark";
  const label = isDark ? "浅色" : "深色";
  byId("btn-theme").textContent = label;
  byId("btn-theme-embed").textContent = label;
}

function initThemeAndSession() {
  const tokenInput = byId("ctx-token");
  try {
    const savedToken = window.sessionStorage.getItem(SESSION_KEYS.token);
    if (savedToken) {
      tokenInput.value = savedToken;
    }
  } catch {
    // Ignore restricted storage contexts.
  }

  for (const fieldId of [
    "ctx-token",
    "ctx-tenant",
    "ctx-user",
    "ctx-agent",
    "ctx-roles",
    "ctx-space",
    "ctx-subject",
  ]) {
    byId(fieldId).addEventListener("input", () => {
      if (fieldId === "ctx-token") {
        try {
          const val = tokenInput.value;
          if (val) {
            window.sessionStorage.setItem(SESSION_KEYS.token, val);
          } else {
            window.sessionStorage.removeItem(SESSION_KEYS.token);
          }
        } catch {
          // Ignore restricted storage contexts.
        }
      }
      if (
        fieldId === "ctx-space" ||
        fieldId === "ctx-tenant" ||
        fieldId === "ctx-user" ||
        fieldId === "ctx-token"
      ) {
        clearAttachmentPreview();
        clearSelectedConnector();
      }
      syncContextSummary();
    });
  }

  const toggleDrawer = () => setContextDrawerOpen(byId("context-drawer").hidden);
  byId("btn-context-toggle").addEventListener("click", toggleDrawer);
  byId("btn-context-toggle-embed").addEventListener("click", toggleDrawer);
  byId("btn-context-close").addEventListener("click", () => setContextDrawerOpen(false));
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && !byId("context-drawer").hidden) {
      setContextDrawerOpen(false);
    }
  });

  const toggleTheme = () => {
    const root = document.documentElement;
    const next = root.dataset.theme === "light" ? "dark" : "light";
    root.dataset.theme = next;
    syncThemeButtons();
    try {
      window.sessionStorage.setItem(SESSION_KEYS.theme, next);
    } catch {
      // Ignore restricted storage contexts.
    }
  };
  byId("btn-theme").addEventListener("click", toggleTheme);
  byId("btn-theme-embed").addEventListener("click", toggleTheme);

  syncContextSummary();
  syncThemeButtons();
}

function initTabs() {
  const tabs = Array.from(document.querySelectorAll(".nav-tab"));
  const panels = Array.from(document.querySelectorAll(".panel"));

  function activate(tabName) {
    for (const tab of tabs) {
      const active = tab.dataset.tab === tabName;
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-selected", active ? "true" : "false");
    }
    for (const panel of panels) {
      const active = panel.dataset.panel === tabName;
      panel.classList.toggle("is-active", active);
      panel.hidden = !active;
    }
  }

  for (const tab of tabs) {
    tab.addEventListener("click", () => activate(tab.dataset.tab));
  }
}

async function pingHealth() {
  const pill = byId("health-pill");
  try {
    const data = await apiRequest("GET", "health");
    pill.className = "health-status is-ok";
    pill.textContent = `${data.status} · v${data.version}`;
  } catch {
    pill.className = "health-status is-danger";
    pill.textContent = "offline";
  }
}

/* ============================================================================
 * Panel 1: Explore / Recall / Reflect / Cold Archive
 * ========================================================================== */

async function handleUriLs() {
  const ctx = getContext();
  const uri = byId("explore-uri").value.trim() || "mem://";
  const asOf = byId("explore-as-of").value.trim();
  const data = await apiRequest("GET", "uriLs", {
    query: { space_id: ctx.spaceId, uri, as_of: asOf },
  });

  const list = byId("uri-nodes-list");
  list.replaceChildren();
  const nodes = data.nodes || [];
  if (!nodes.length) {
    list.appendChild(el("li", "muted small", `No nodes under ${data.uri}`));
    return;
  }
  for (const node of nodes) {
    const li = document.createElement("li");
    const btn = el("button", "uri-node-btn");
    btn.type = "button";

    const left = el("span", "mono", `${node.kind === "dir" ? "[dir] " : "[file] "}${node.uri}`);
    const right = badge(
      node.kind === "dir" ? `${node.item_count} items` : node.abstract_l0 ? shortId(node.abstract_l0, 28) : "file",
      node.kind === "dir" ? "info" : "muted"
    );
    btn.append(left, right);
    btn.addEventListener("click", () => {
      byId("explore-uri").value = node.uri;
      if (node.kind === "dir") {
        runAction(handleUriLs);
      } else {
        runAction(handleUriRead);
      }
    });
    li.appendChild(btn);
    list.appendChild(li);
  }
}

async function handleUriRead() {
  const ctx = getContext();
  const uri = byId("explore-uri").value.trim() || "mem://";
  const tier = byId("explore-tier").value;
  const asOf = byId("explore-as-of").value.trim();
  const data = await apiRequest("GET", "uriRead", {
    query: { space_id: ctx.spaceId, uri, tier, as_of: asOf },
  });
  byId("uri-content-pre").textContent = data.content || "(empty)";
}

async function handleRecall() {
  const ctx = getContext();
  const queryText = byId("recall-query").value.trim();
  if (!queryText) {
    setStatus("Please enter a recall query.", "warn");
    return;
  }
  const body = {
    query: queryText,
    subject_id: ctx.subjectId || null,
    top_k: Number.parseInt(byId("recall-top-k").value, 10) || 10,
    budget_tokens: Number.parseInt(byId("recall-budget").value, 10) || 2048,
    graph_hops: Number.parseInt(byId("recall-hops").value, 10) || 0,
  };
  const asOf = byId("recall-as-of").value.trim();
  if (asOf) {
    body.as_of = asOf;
  }

  const data = await apiRequest("POST", "recall", {
    pathParams: { space_id: ctx.spaceId },
    body,
  });

  const meta = byId("recall-meta");
  meta.replaceChildren(
    badge(`items=${(data.items || []).length}`, "info"),
    badge(`tokens≈${data.used_tokens_estimate ?? 0}`, "muted"),
    badge(`graph+${data.graph_expanded_count ?? 0}`, "muted"),
    badge(`${Number(data.latency_ms || 0).toFixed(1)} ms`, "muted"),
    badge(data.reranked ? "reranked" : "rrf", data.reranked ? "ok" : "muted")
  );
  if (data.degraded) {
    meta.appendChild(badge("degraded", "warn"));
  }

  const tbody = byId("recall-results-body");
  tbody.replaceChildren();
  const items = data.items || [];
  if (!items.length) {
    tbody.appendChild(emptyRow(4, "未召回匹配记忆"));
    return;
  }
  for (const item of items) {
    const tr = document.createElement("tr");
    const tdLayer = document.createElement("td");
    tdLayer.append(badge(item.layer, "info"), document.createTextNode(" "), badge(item.visibility, statusTone(item.visibility)));
    const tdUri = el("td", "mono", item.uri_path);
    const tdText = el("td", "", item.text);
    const tdConf = el("td", "mono", Number(item.confidence ?? 0).toFixed(2));
    tr.append(tdLayer, tdUri, tdText, tdConf);
    tbody.appendChild(tr);
  }
}

async function handleReflect() {
  const ctx = getContext();
  const queryText = byId("reflect-query").value.trim();
  if (!queryText) {
    setStatus("Please enter a reflect question.", "warn");
    return;
  }
  const body = {
    query: queryText,
    subject_id: ctx.subjectId || null,
    max_hops: Number.parseInt(byId("reflect-max-hops").value, 10) || 2,
    budget_tokens: Number.parseInt(byId("reflect-budget").value, 10) || 3072,
  };
  const data = await apiRequest("POST", "reflect", {
    pathParams: { space_id: ctx.spaceId },
    body,
  });

  const meta = byId("reflect-meta");
  meta.replaceChildren(
    badge(`hops=${data.hops_executed ?? 0}`, "info"),
    badge(`evidence=${data.evidence_count ?? 0}`, "muted"),
    badge(`citations=${(data.citations || []).length}`, "ok"),
    badge(`${Number(data.latency_ms || 0).toFixed(1)} ms`, "muted")
  );
  if (data.degraded) {
    meta.appendChild(badge("degraded", "warn"));
  }

  const answerBox = byId("reflect-answer");
  answerBox.classList.remove("muted");
  answerBox.textContent = data.answer || "(no answer)";

  const list = byId("reflect-citations");
  list.replaceChildren();
  for (const cite of data.citations || []) {
    const li = el("li", "citation-item");
    const header = el("div", "meta-strip");
    header.append(
      badge(`[${cite.index}]`, "info"),
      badge(cite.kind, "muted")
    );
    if (cite.visibility) {
      header.appendChild(badge(cite.visibility, statusTone(cite.visibility)));
    }
    const target = cite.uri_path || cite.slot_key || cite.memory_id || cite.source_id || "";
    if (target) {
      header.appendChild(el("span", "mono muted", target));
    }
    li.append(header, el("div", "", cite.excerpt || ""));
    list.appendChild(li);
  }
}

async function handleArchive() {
  const ctx = getContext();
  const body = {
    older_than_days: Number.parseInt(byId("archive-days").value, 10) || 0,
    limit: Number.parseInt(byId("archive-limit").value, 10) || 100,
    include_offloaded: byId("archive-offloaded").checked,
  };
  const data = await apiRequest("POST", "archive", {
    pathParams: { space_id: ctx.spaceId },
    body,
  });
  const container = byId("archive-summary");
  container.replaceChildren(
    makeKpiCard("archive_enabled", String(Boolean(data.archive_enabled))),
    makeKpiCard("scanned_sources", String(data.scanned_sources ?? 0)),
    makeKpiCard("archived_count", String(data.archived_count ?? 0)),
    makeKpiCard("skipped_count", String(data.skipped_count ?? 0)),
    makeKpiCard("archived_bytes", formatBytes(data.archived_bytes))
  );
}

/* ============================================================================
 * Panel 2: Team Review Queue & Space Policy
 * ========================================================================== */

async function handleSavePolicy() {
  const ctx = getContext();
  const body = {
    review_policy: byId("policy-select").value,
    review_require_self_approval: byId("policy-self-approval").checked,
  };
  const space = await apiRequest("PATCH", "spaceConfig", {
    pathParams: { space_id: ctx.spaceId },
    body,
  });
  const cfg = space.config || {};
  byId("policy-status").replaceChildren(
    badge(`space=${space.id}`, "info"),
    badge(`policy=${cfg.review_policy || body.review_policy}`, "ok"),
    badge(`self_approval=${Boolean(cfg.review_require_self_approval)}`, "muted")
  );
}

async function handleReviewAction(reviewId, routeKey) {
  const ctx = getContext();
  const reason = byId("reviews-reason").value.trim();
  await apiRequest("POST", routeKey, {
    pathParams: { space_id: ctx.spaceId, review_id: reviewId },
    body: { reason },
  });
  await handleLoadReviews();
}

async function handleLoadReviews() {
  const ctx = getContext();
  const data = await apiRequest("GET", "reviewsList", {
    pathParams: { space_id: ctx.spaceId },
    query: {
      status: byId("reviews-status-filter").value,
      kind: byId("reviews-kind-filter").value,
    },
  });
  const reviews = data.reviews || [];
  byId("reviews-count").textContent = `${reviews.length} items`;

  const tbody = byId("reviews-table-body");
  tbody.replaceChildren();
  if (!reviews.length) {
    tbody.appendChild(emptyRow(7, "当前过滤条件下无审批项"));
    return;
  }

  for (const item of reviews) {
    const tr = document.createElement("tr");

    const tdId = document.createElement("td");
    const idCode = el("div", "mono", shortId(item.id, 18));
    idCode.title = item.id;
    tdId.append(idCode, badge(item.kind, "muted"));

    const tdStatus = document.createElement("td");
    tdStatus.appendChild(badge(item.status, statusTone(item.status)));

    const tdTarget = document.createElement("td");
    tdTarget.append(
      badge(item.visibility, statusTone(item.visibility)),
      el("div", "mono muted", item.target_key || item.uri_path || "-")
    );

    const tdVer = el(
      "td",
      "mono",
      item.expected_version !== null && item.expected_version !== undefined
        ? `v${item.expected_version}`
        : "-"
    );

    const tdSub = el("td", "mono", item.submitted_by || "-");

    const payloadText = JSON.stringify(item.payload || {});
    const tdPayload = document.createElement("td");
    const span = el("span", "mono truncate", payloadText);
    span.title = payloadText;
    tdPayload.appendChild(span);

    const tdAct = el("td", "action-cell");
    if (item.status === "pending") {
      const btnApprove = el("button", "btn btn-primary btn-sm", "Approve");
      btnApprove.type = "button";
      btnApprove.addEventListener("click", () => runAction(() => handleReviewAction(item.id, "reviewApprove")));

      const btnReject = el("button", "btn btn-danger btn-sm", "Reject");
      btnReject.type = "button";
      btnReject.addEventListener("click", () => runAction(() => handleReviewAction(item.id, "reviewReject")));

      const btnCancel = el("button", "btn btn-ghost btn-sm", "Cancel");
      btnCancel.type = "button";
      btnCancel.addEventListener("click", () => runAction(() => handleReviewAction(item.id, "reviewCancel")));

      tdAct.append(btnApprove, btnReject, btnCancel);
    } else if (item.status === "approved") {
      const btnRetract = el("button", "btn btn-danger btn-sm", "Retract");
      btnRetract.type = "button";
      btnRetract.addEventListener("click", () => runAction(() => handleReviewAction(item.id, "reviewRetract")));
      tdAct.appendChild(btnRetract);
    } else {
      tdAct.appendChild(el("span", "muted small", item.decided_by || "closed"));
    }

    tr.append(tdId, tdStatus, tdTarget, tdVer, tdSub, tdPayload, tdAct);
    tbody.appendChild(tr);
  }
}

/* ============================================================================
 * Panel 3: Structured Slots & 4-Tier ACL
 * ========================================================================== */

async function handleLoadSlots() {
  const ctx = getContext();
  const data = await apiRequest("GET", "slotsList", {
    pathParams: { space_id: ctx.spaceId },
    query: {
      subject_id: ctx.subjectId,
      prefix: byId("slots-prefix").value,
      as_of: byId("slots-as-of").value,
    },
  });
  const slots = data.slots || [];
  const tbody = byId("slots-table-body");
  tbody.replaceChildren();
  if (!slots.length) {
    tbody.appendChild(emptyRow(6, "暂无可见结构化槽位"));
    return;
  }

  for (const slot of slots) {
    const tr = document.createElement("tr");
    const valStr = JSON.stringify(slot.value);

    const tdKey = el("td", "mono", slot.slot_key);
    const tdVal = document.createElement("td");
    const valSpan = el("span", "mono truncate", valStr);
    valSpan.title = valStr;
    tdVal.appendChild(valSpan);
    const tdType = document.createElement("td");
    tdType.appendChild(badge(slot.value_type, "muted"));
    const tdVis = document.createElement("td");
    tdVis.appendChild(badge(slot.visibility, statusTone(slot.visibility)));
    const tdVer = document.createElement("td");
    tdVer.append(badge(`v${slot.version}`, "info"), document.createTextNode(" "), badge(slot.status, statusTone(slot.status)));

    const tdAct = el("td", "action-cell");
    const btnEdit = el("button", "btn btn-secondary btn-sm", "Edit");
    btnEdit.type = "button";
    btnEdit.addEventListener("click", () => {
      byId("slot-key").value = slot.slot_key;
      byId("slot-value").value = typeof slot.value === "string" ? slot.value : JSON.stringify(slot.value);
      byId("slot-type").value = slot.value_type || "";
      byId("slot-visibility").value = slot.visibility || "private";
      byId("slot-expected-version").value = String(slot.version ?? "");
    });

    const btnInv = el("button", "btn btn-danger btn-sm", "Invalidate");
    btnInv.type = "button";
    btnInv.addEventListener("click", () =>
      runAction(async () => {
        await apiRequest("POST", "slotInvalidate", {
          pathParams: { space_id: ctx.spaceId, slot_key: slot.slot_key },
          body: {
            subject_id: slot.subject_id || ctx.subjectId,
            expected_version: slot.version,
            reason: byId("slot-reason").value.trim() || "invalidated via web console",
          },
        });
        await handleLoadSlots();
      })
    );

    tdAct.append(btnEdit, btnInv);
    tr.append(tdKey, tdVal, tdType, tdVis, tdVer, tdAct);
    tbody.appendChild(tr);
  }
}

async function handleUpsertSlot() {
  const ctx = getContext();
  const slotKey = byId("slot-key").value.trim();
  if (!slotKey) {
    setStatus("slot_key is required.", "warn");
    return;
  }
  const valueType = byId("slot-type").value;
  let parsedValue;
  try {
    parsedValue = parseSlotValue(byId("slot-value").value, valueType);
  } catch (err) {
    setStatus(err.message, "warn");
    return;
  }

  const body = {
    subject_id: ctx.subjectId || null,
    value: parsedValue,
    visibility: byId("slot-visibility").value,
    reason: byId("slot-reason").value.trim(),
  };
  if (valueType) {
    body.value_type = valueType;
  }
  const expectedVer = parseOptionalInt("slot-expected-version");
  if (expectedVer !== null) {
    body.expected_version = expectedVer;
  }

  await apiRequest("PUT", "slotUpsert", {
    pathParams: { space_id: ctx.spaceId, slot_key: slotKey },
    body,
  });
  await handleLoadSlots();
}

async function handleLoadAcl() {
  const ctx = getContext();
  const entries = await apiRequest("GET", "aclList", {
    pathParams: { space_id: ctx.spaceId },
  });
  const tbody = byId("acl-table-body");
  tbody.replaceChildren();
  if (!Array.isArray(entries) || !entries.length) {
    tbody.appendChild(emptyRow(4, "当前空间暂无显式 ACL 授权"));
    return;
  }
  for (const entry of entries) {
    const tr = document.createElement("tr");
    const tdPerm = document.createElement("td");
    tdPerm.appendChild(badge(entry.permission, entry.permission === "admin" ? "warn" : "ok"));
    tr.append(
      el("td", "mono", entry.principal_id),
      el("td", "mono", entry.role),
      el("td", "mono", entry.resource_uri_prefix),
      tdPerm
    );
    tbody.appendChild(tr);
  }
}

async function handleGrantAcl() {
  const ctx = getContext();
  const principalId = byId("acl-principal").value.trim();
  if (!principalId) {
    setStatus("principal_id is required to grant ACL.", "warn");
    return;
  }
  const body = {
    principal_id: principalId,
    role: byId("acl-role").value.trim() || "member",
    resource_uri_prefix: byId("acl-uri-prefix").value.trim() || "mem://",
    permission: byId("acl-permission").value,
  };
  await apiRequest("POST", "aclGrant", {
    pathParams: { space_id: ctx.spaceId },
    body,
  });
  await handleLoadAcl();
}

/* ============================================================================
 * Panel 4: Entity Light Graph (Safe SVG + Tables + Mermaid)
 * ========================================================================== */

function renderGraphSvg(graph) {
  const svg = byId("graph-svg");
  const svgNs = svg.namespaceURI;
  svg.replaceChildren();

  const entities = (graph.entities || []).slice(0, 14);
  const nodes = (graph.nodes || []).slice(0, 16);
  const links = graph.links || [];
  const inspector = byId("graph-inspector");

  if (!entities.length && !nodes.length) {
    const emptyText = document.createElementNS(svgNs, "text");
    emptyText.setAttribute("x", "380");
    emptyText.setAttribute("y", "170");
    emptyText.setAttribute("text-anchor", "middle");
    emptyText.setAttribute("class", "graph-label");
    emptyText.textContent = "当前查询条件下无实体或记忆节点";
    svg.appendChild(emptyText);
    return;
  }

  const positions = new Map();
  const entityY = 92;
  const memoryY = 236;
  const width = 760;

  entities.forEach((entity, idx) => {
    const x = ((idx + 1) * width) / (entities.length + 1);
    positions.set(`entity:${entity.id}`, { x, y: entityY });
  });

  nodes.forEach((mem, idx) => {
    const x = ((idx + 1) * width) / (nodes.length + 1);
    positions.set(`mem:${mem.id}`, { x, y: memoryY });
  });

  const edgeGroup = document.createElementNS(svgNs, "g");
  for (const link of links) {
    const p1 = positions.get(`mem:${link.from_memory_id}`);
    const p2 = positions.get(`mem:${link.to_memory_id}`);
    if (p1 && p2) {
      const path = document.createElementNS(svgNs, "path");
      const midX = (p1.x + p2.x) / 2;
      const arcY = memoryY - Math.min(82, 26 + Math.abs(p2.x - p1.x) * 0.14);
      path.setAttribute("d", `M ${p1.x.toFixed(1)} ${p1.y.toFixed(1)} Q ${midX.toFixed(1)} ${arcY.toFixed(1)} ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`);
      path.setAttribute("fill", "none");
      path.setAttribute("stroke", "var(--graph-edge)");
      path.setAttribute("stroke-width", "1.6");
      edgeGroup.appendChild(path);
    }
    if (link.entity_id) {
      const pe = positions.get(`entity:${link.entity_id}`);
      for (const targetPos of [p1, p2]) {
        if (pe && targetPos) {
          const line = document.createElementNS(svgNs, "line");
          line.setAttribute("x1", pe.x.toFixed(1));
          line.setAttribute("y1", pe.y.toFixed(1));
          line.setAttribute("x2", targetPos.x.toFixed(1));
          line.setAttribute("y2", targetPos.y.toFixed(1));
          line.setAttribute("stroke", "var(--graph-edge)");
          line.setAttribute("stroke-dasharray", "3 3");
          line.setAttribute("stroke-width", "1.2");
          edgeGroup.appendChild(line);
        }
      }
    }
  }
  svg.appendChild(edgeGroup);

  const nodeGroup = document.createElementNS(svgNs, "g");
  for (const entity of entities) {
    const pos = positions.get(`entity:${entity.id}`);
    const g = document.createElementNS(svgNs, "g");
    g.setAttribute("class", "graph-node");
    const circle = document.createElementNS(svgNs, "circle");
    circle.setAttribute("cx", pos.x.toFixed(1));
    circle.setAttribute("cy", pos.y.toFixed(1));
    circle.setAttribute("r", "16");
    circle.setAttribute("fill", "var(--graph-entity)");
    const label = document.createElementNS(svgNs, "text");
    label.setAttribute("x", pos.x.toFixed(1));
    label.setAttribute("y", String(pos.y - 24));
    label.setAttribute("text-anchor", "middle");
    label.setAttribute("class", "graph-label");
    label.textContent = shortId(entity.name, 14);

    g.addEventListener("click", () => {
      inspector.classList.remove("muted");
      inspector.textContent = `Entity [${entity.entity_type}] ${entity.name} | visibility=${entity.visibility} | mentions=${entity.mention_count}`;
    });
    g.append(circle, label);
    nodeGroup.appendChild(g);
  }

  for (const mem of nodes) {
    const pos = positions.get(`mem:${mem.id}`);
    const g = document.createElementNS(svgNs, "g");
    g.setAttribute("class", "graph-node");
    const rect = document.createElementNS(svgNs, "rect");
    rect.setAttribute("x", (pos.x - 16).toFixed(1));
    rect.setAttribute("y", (pos.y - 12).toFixed(1));
    rect.setAttribute("width", "32");
    rect.setAttribute("height", "24");
    rect.setAttribute("rx", "6");
    rect.setAttribute("fill", "var(--graph-memory)");
    const label = document.createElementNS(svgNs, "text");
    label.setAttribute("x", pos.x.toFixed(1));
    label.setAttribute("y", String(pos.y + 30));
    label.setAttribute("text-anchor", "middle");
    label.setAttribute("class", "graph-label");
    label.textContent = shortId(mem.content, 12);

    g.addEventListener("click", () => {
      inspector.classList.remove("muted");
      inspector.textContent = `Memory [${mem.layer}/${mem.visibility}] ${mem.id}: ${mem.content}`;
    });
    g.append(rect, label);
    nodeGroup.appendChild(g);
  }
  svg.appendChild(nodeGroup);
}

async function handleLoadGraph() {
  const ctx = getContext();
  const baseQuery = {
    hops: byId("graph-hops").value,
    entity: byId("graph-entity").value,
    as_of: byId("graph-as-of").value,
    limit: byId("graph-limit").value,
  };
  const [graph, mermaidText] = await Promise.all([
    apiRequest("GET", "graph", {
      pathParams: { space_id: ctx.spaceId },
      query: baseQuery,
    }),
    apiRequest("GET", "graph", {
      pathParams: { space_id: ctx.spaceId },
      query: { ...baseQuery, format: "mermaid" },
      acceptText: true,
    }),
  ]);

  byId("graph-stats").replaceChildren(
    badge(`hops=${graph.hops ?? 0}`, "info"),
    badge(`entities=${(graph.entities || []).length}`, "ok"),
    badge(`nodes=${(graph.nodes || []).length}`, "muted"),
    badge(`links=${(graph.links || []).length}`, "muted")
  );

  renderGraphSvg(graph);
  byId("graph-mermaid-pre").textContent = mermaidText || "(empty mermaid)";

  const entBody = byId("graph-entities-body");
  entBody.replaceChildren();
  if (!(graph.entities || []).length) {
    entBody.appendChild(emptyRow(4, "暂无实体"));
  } else {
    for (const ent of graph.entities) {
      const tr = document.createElement("tr");
      const tdVis = document.createElement("td");
      tdVis.appendChild(badge(ent.visibility, statusTone(ent.visibility)));
      tr.append(
        el("td", "", ent.name),
        el("td", "mono", ent.entity_type),
        tdVis,
        el("td", "mono", String(ent.mention_count ?? 1))
      );
      entBody.appendChild(tr);
    }
  }

  const nodeBody = byId("graph-nodes-body");
  nodeBody.replaceChildren();
  if (!(graph.nodes || []).length) {
    nodeBody.appendChild(emptyRow(2, "暂无记忆节点"));
  } else {
    for (const node of graph.nodes) {
      const tr = document.createElement("tr");
      const tdMeta = document.createElement("td");
      tdMeta.append(badge(node.layer, "info"), document.createTextNode(" "), badge(node.visibility, statusTone(node.visibility)));
      tr.append(tdMeta, el("td", "", node.content));
      nodeBody.appendChild(tr);
    }
  }

  const linkBody = byId("graph-links-body");
  linkBody.replaceChildren();
  if (!(graph.links || []).length) {
    linkBody.appendChild(emptyRow(3, "暂无边关系"));
  } else {
    for (const link of graph.links) {
      const tr = document.createElement("tr");
      const tdType = document.createElement("td");
      tdType.appendChild(badge(link.link_type, "muted"));
      tr.append(
        tdType,
        el("td", "mono", `${shortId(link.from_memory_id, 8)} → ${shortId(link.to_memory_id, 8)}`),
        el("td", "mono", Number(link.weight ?? 1).toFixed(2))
      );
      linkBody.appendChild(tr);
    }
  }
}

async function handleCopyMermaid() {
  const text = byId("graph-mermaid-pre").textContent || "";
  if (!navigator.clipboard) {
    setStatus("Clipboard API unavailable in this browser context.", "warn");
    return;
  }
  await navigator.clipboard.writeText(text);
  setStatus("Copied Mermaid source to clipboard.", "ok");
}

/* ============================================================================
 * Panel 5: RTBF Erasure & Tamper-Evident Deletion Certificate
 * ========================================================================== */

async function handleErasure(dryRun) {
  const ctx = getContext();
  const scope = byId("erasure-scope").value;
  const body = {
    dry_run: dryRun,
    space_id: scope === "space" ? ctx.spaceId : null,
    reason: byId("erasure-reason").value.trim(),
  };
  const data = await apiRequest("POST", "erasureExecute", {
    pathParams: { subject_id: ctx.subjectId },
    body,
  });

  if (dryRun) {
    const preview = data.preview || {};
    byId("erasure-preview-kpis").replaceChildren(
      makeKpiCard("total_affected", String(preview.total_affected ?? 0)),
      makeKpiCard("s3_archive_objects", String(preview.s3_archive_objects ?? 0)),
      makeKpiCard("active_subject_keys", String(preview.active_subject_keys ?? 0)),
      makeKpiCard("redis_cache_keys", String(preview.redis_cache_keys ?? 0)),
      makeKpiCard("md_files", String(preview.md_files ?? 0))
    );

    const tbody = byId("erasure-preview-table-body");
    tbody.replaceChildren();
    const counts = preview.db_counts || {};
    const entries = Object.entries(counts);
    if (!entries.length) {
      tbody.appendChild(emptyRow(2, "DB 影响表计数为 0"));
    } else {
      for (const [table, count] of entries) {
        const tr = document.createElement("tr");
        tr.append(el("td", "mono", table), el("td", "mono", String(count)));
        tbody.appendChild(tr);
      }
    }
    return;
  }

  byId("erasure-confirm-check").checked = false;
  byId("btn-erasure-execute").disabled = true;

  const box = byId("erasure-result-box");
  box.hidden = false;
  const scan = data.post_scan || {};
  const cert = data.certificate || {};
  const badges = el("div", "meta-strip");
  badges.append(
    badge(scan.verified_zero ? "ZERO RESIDUE VERIFIED" : `RESIDUE=${scan.total_residue ?? "?"}`, scan.verified_zero ? "ok" : "danger"),
    badge(cert.key_destroyed ? "DEK DESTROYED" : "NO ACTIVE DEK", cert.key_destroyed ? "ok" : "muted")
  );
  box.replaceChildren(
    badges,
    el("div", "mono", `request_id: ${data.request_id || "-"}`),
    el("div", "mono", `subject_id_hash: ${data.subject_id_hash || "-"}`),
    el("div", "mono", `certificate_sha256: ${cert.certificate_sha256 || "-"}`)
  );
  await handleLoadErasureRequests();
}

async function handleVerifyCertificate(requestId) {
  const res = await apiRequest("POST", "erasureVerify", {
    pathParams: { request_id: requestId },
  });
  const panel = byId("erasure-verify-result");
  panel.hidden = false;
  const strip = el("div", "meta-strip");
  strip.append(
    badge(res.valid ? "VALID" : "INVALID", res.valid ? "ok" : "danger"),
    badge(res.tampered ? "TAMPERED" : "INTACT", res.tampered ? "danger" : "ok"),
    badge(
      res.verified_zero_residue ? "ZERO RESIDUE" : "RESIDUE FOUND",
      res.verified_zero_residue ? "ok" : "warn"
    ),
    badge(`${res.signature_algorithm} (${res.signing_key_id})`, "info")
  );
  panel.replaceChildren(
    strip,
    el("div", "mono", `request_id: ${res.request_id}`),
    el("div", "small muted", res.reason || "Signature and DB columns match.")
  );
}

async function handleLoadErasureRequests() {
  const limit = Number.parseInt(byId("erasure-list-limit").value, 10) || 50;
  const data = await apiRequest("GET", "erasureRequests", {
    query: { limit },
  });
  const requests = data.requests || [];
  const tbody = byId("erasure-requests-body");
  tbody.replaceChildren();
  if (!requests.length) {
    tbody.appendChild(emptyRow(4, "暂无被遗忘权审计台账记录"));
    return;
  }

  for (const rec of requests) {
    const tr = document.createElement("tr");
    const tdReq = document.createElement("td");
    const idLine = el("div", "mono", shortId(rec.id, 20));
    idLine.title = rec.id;
    const hashLine = el("div", "mono muted", `hash:${shortId(rec.subject_id_hash, 12)}`);
    hashLine.title = rec.subject_id_hash;
    tdReq.append(idLine, hashLine);

    const tdStatus = document.createElement("td");
    const verifiedZero = Boolean(rec.post_scan?.verified_zero);
    tdStatus.append(
      badge(rec.status, statusTone(rec.status)),
      document.createTextNode(" "),
      badge(verifiedZero ? "zero_residue" : "residue", verifiedZero ? "ok" : "danger")
    );

    const tdSha = el("td", "mono", shortId(rec.certificate_sha256, 18));
    tdSha.title = rec.certificate_sha256 || "";

    const tdAct = el("td", "action-cell");
    const btnVerify = el("button", "btn btn-primary btn-sm", "Verify");
    btnVerify.type = "button";
    btnVerify.addEventListener("click", () => runAction(() => handleVerifyCertificate(rec.id)));
    tdAct.appendChild(btnVerify);

    tr.append(tdReq, tdStatus, tdSha, tdAct);
    tbody.appendChild(tr);
  }
}

/* ============================================================================
 * Panel 6: Tenant Quotas, Usage Cost Dashboard & /metrics
 * ========================================================================== */

function renderQuotaMeters(quota, resources) {
  const container = byId("quota-meters");
  container.replaceChildren();
  if (!quota && !resources) {
    return;
  }
  const q = quota || {};
  const r = resources || {};

  const rows = [
    {
      label: "Monthly Token Budget",
      current: Number(r.current_month_tokens || 0),
      limit: q.monthly_token_budget,
      fmt: (v) => String(v),
    },
    {
      label: "Active Memories",
      current: Number(r.active_memories || 0),
      limit: q.max_active_memories,
      fmt: (v) => String(v),
    },
    {
      label: "Storage Bytes",
      current: Number(r.storage_bytes || 0),
      limit: q.max_storage_bytes,
      fmt: (v) => formatBytes(v),
    },
  ];

  for (const item of rows) {
    const row = el("div", "meter-row");
    const pct = item.limit ? Math.min(100, Math.round((item.current / item.limit) * 100)) : 0;
    const head = el("div", "meter-head");
    head.append(
      el("span", "", item.label),
      el(
        "span",
        "mono muted",
        item.limit ? `${item.fmt(item.current)} / ${item.fmt(item.limit)} (${pct}%)` : `${item.fmt(item.current)} / Unlimited`
      )
    );
    const progress = document.createElement("progress");
    progress.className = "meter-progress";
    if (pct >= 95) {
      progress.classList.add("is-danger");
    } else if (pct >= 80) {
      progress.classList.add("is-warn");
    }
    progress.max = 100;
    progress.value = item.limit ? pct : 0;
    row.append(head, progress);
    container.appendChild(row);
  }
}

function populateBreakdownTable(tbodyId, rows) {
  const tbody = byId(tbodyId);
  tbody.replaceChildren();
  if (!rows || !rows.length) {
    tbody.appendChild(emptyRow(4, "暂无明细"));
    return;
  }
  for (const item of rows) {
    const tr = document.createElement("tr");
    tr.append(
      el("td", "mono", item.key),
      el("td", "mono", String(item.call_count ?? 0)),
      el("td", "mono", String(item.total_tokens ?? 0)),
      el("td", "mono", formatCost(item.cost_usd))
    );
    tbody.appendChild(tr);
  }
}

async function handleLoadQuotas() {
  const ctx = getContext();
  const data = await apiRequest("GET", "tenantQuotas", {
    pathParams: { tenant_id: ctx.tenantId },
  });
  byId("quota-max-qps").value = data.max_qps ?? "";
  byId("quota-monthly-tokens").value = data.monthly_token_budget ?? "";
  byId("quota-max-memories").value = data.max_active_memories ?? "";
  byId("quota-max-storage").value = data.max_storage_bytes ?? "";
  byId("quota-meta").replaceChildren(
    badge(`tenant=${data.tenant_id}`, "info"),
    badge(`max_qps=${data.max_qps ?? "∞"}`, "muted"),
    badge(`updated_by=${data.updated_by || "default"}`, "muted")
  );
}

async function handleSaveQuotas() {
  const ctx = getContext();
  const body = {
    max_qps: parseOptionalInt("quota-max-qps"),
    monthly_token_budget: parseOptionalInt("quota-monthly-tokens"),
    max_active_memories: parseOptionalInt("quota-max-memories"),
    max_storage_bytes: parseOptionalInt("quota-max-storage"),
  };
  const saved = await apiRequest("PUT", "tenantQuotas", {
    pathParams: { tenant_id: ctx.tenantId },
    body,
  });
  byId("quota-meta").replaceChildren(
    badge(`tenant=${saved.tenant_id}`, "ok"),
    badge(`max_qps=${saved.max_qps ?? "∞"}`, "info"),
    badge(`updated_by=${saved.updated_by || ctx.userId}`, "muted")
  );
  await handleLoadUsage();
}

async function handleLoadUsage() {
  const ctx = getContext();
  const scope = byId("usage-scope").value;
  const data = await apiRequest("GET", "tenantUsage", {
    pathParams: { tenant_id: ctx.tenantId },
    query: {
      space_id: scope === "current" ? ctx.spaceId : "",
      operation: byId("usage-operation").value,
    },
  });

  const res = data.current_resources || {};
  byId("usage-kpis").replaceChildren(
    makeKpiCard("total_calls", String(data.total_calls ?? 0)),
    makeKpiCard("total_tokens", String(data.total_tokens ?? 0)),
    makeKpiCard("total_cost_usd", formatCost(data.total_cost_usd)),
    makeKpiCard("active_memories", String(res.active_memories ?? 0)),
    makeKpiCard("storage_bytes", formatBytes(res.storage_bytes))
  );

  renderQuotaMeters(data.current_quota, data.current_resources);
  populateBreakdownTable("usage-by-op-body", data.by_operation);
  populateBreakdownTable("usage-by-model-body", data.by_model);
  populateBreakdownTable("usage-by-space-body", data.by_space);
  populateBreakdownTable("usage-by-day-body", data.by_day);
}

async function handleLoadMetrics() {
  const text = await apiRequest("GET", "metrics", { acceptText: true });
  byId("metrics-pre").textContent = text || "(empty /metrics)";
}

async function handleLoadMemory() {
  const memoryId = byId("edit-memory-id").value.trim();
  if (!memoryId) {
    setStatus("请填写记忆 ID", "warn");
    return;
  }
  const [item, revisions] = await Promise.all([
    apiRequest("GET", "memoryGet", { pathParams: { memory_id: memoryId } }),
    apiRequest("GET", "memoryRevisions", { pathParams: { memory_id: memoryId } }),
  ]);
  byId("edit-memory-text").value = item.text || "";
  byId("edit-memory-meta").replaceChildren(
    badge(`v${item.version ?? 1}`, "info"),
    badge(item.visibility || "private", statusTone(item.visibility)),
    badge(`prompt=${item.prompt_version || "v1"}`, "muted")
  );
  const tbody = byId("revisions-table-body");
  tbody.replaceChildren();
  const rows = Array.isArray(revisions) ? revisions : [];
  if (!rows.length) {
    tbody.appendChild(emptyRow(4, "暂无修订史"));
    return;
  }
  for (const rev of rows) {
    const tr = document.createElement("tr");
    tr.append(
      el("td", "mono small", rev.id || ""),
      el("td", "", rev.action || ""),
      el("td", "mono small", rev.actor_id || ""),
      el("td", "small", rev.reason || "")
    );
    tbody.appendChild(tr);
  }
}

async function handleSaveMemory() {
  const memoryId = byId("edit-memory-id").value.trim();
  const text = byId("edit-memory-text").value.trim();
  if (!memoryId || !text) {
    setStatus("请填写记忆 ID 与编辑正文", "warn");
    return;
  }
  await apiRequest("PATCH", "memoryPatch", {
    pathParams: { memory_id: memoryId },
    body: {
      text,
      reason: byId("edit-memory-reason").value.trim(),
    },
  });
  await handleLoadMemory();
}

async function handleRollbackMemory() {
  const memoryId = byId("edit-memory-id").value.trim();
  if (!memoryId) {
    setStatus("请填写记忆 ID", "warn");
    return;
  }
  const revId = byId("rollback-revision-id").value.trim();
  const body = { reason: byId("edit-memory-reason").value.trim() };
  if (revId) {
    body.revision_id = revId;
  }
  await apiRequest("POST", "memoryRollback", {
    pathParams: { memory_id: memoryId },
    body,
  });
  await handleLoadMemory();
}

async function handleReExtract(dryRun) {
  const ctx = getContext();
  const fromVer = byId("reextract-from-version").value.trim();
  if (!fromVer) {
    setStatus("请填写旧 Prompt 版本", "warn");
    return;
  }
  const limitVal = Number.parseInt(byId("reextract-limit").value, 10) || 50;
  const data = await apiRequest("POST", "reExtract", {
    pathParams: { space_id: ctx.spaceId },
    body: {
      from_prompt_version: fromVer,
      dry_run: dryRun,
      limit: limitVal,
    },
  });
  byId("reextract-summary").replaceChildren(
    makeKpiCard("mode", data.dry_run ? "dry_run" : "executed"),
    makeKpiCard("matched", String(data.matched_memory_count ?? 0)),
    makeKpiCard("sources", String(data.matched_source_count ?? 0)),
    makeKpiCard("created", String((data.created_memory_ids || []).length))
  );
}

async function handleLoadScopedKeys() {
  const ctx = getContext();
  const data = await apiRequest("GET", "scopedKeys", {
    pathParams: { space_id: ctx.spaceId },
  });
  const tbody = byId("scoped-keys-table-body");
  tbody.replaceChildren();
  const keys = data.keys || [];
  if (!keys.length) {
    tbody.appendChild(emptyRow(5, "暂无空间密钥"));
    return;
  }
  for (const key of keys) {
    const tr = document.createElement("tr");
    const statusText = key.revoked_at ? "revoked" : "active";
    const actionTd = document.createElement("td");
    if (!key.revoked_at) {
      const btn = el("button", "btn btn-sm btn-danger", "吊销");
      btn.type = "button";
      btn.addEventListener("click", () =>
        runAction(async () => {
          await apiRequest("DELETE", "scopedKeyRevoke", {
            pathParams: { space_id: ctx.spaceId, key_id: key.id },
          });
          await handleLoadScopedKeys();
        })
      );
      actionTd.appendChild(btn);
    } else {
      actionTd.appendChild(badge("已吊销", "muted"));
    }
    tr.append(
      el("td", "", key.name || ""),
      el("td", "mono small", key.key_prefix || ""),
      el("td", "mono small", (key.permissions || []).join(",")),
      (() => {
        const td = document.createElement("td");
        td.appendChild(badge(statusText, statusTone(statusText)));
        return td;
      })(),
      actionTd
    );
    tbody.appendChild(tr);
  }
}

async function handleCreateScopedKey() {
  const ctx = getContext();
  const name = byId("scoped-key-name").value.trim();
  if (!name) {
    setStatus("请填写密钥名称", "warn");
    return;
  }
  const perms = byId("scoped-key-perms")
    .value.split(",")
    .map((p) => p.trim())
    .filter(Boolean);
  const res = await apiRequest("POST", "scopedKeys", {
    pathParams: { space_id: ctx.spaceId },
    body: { name, permissions: perms },
  });
  byId("scoped-key-created").replaceChildren(
    badge("仅显示一次", "warn"),
    el("span", "mono small", res.api_key || "")
  );
  await handleLoadScopedKeys();
}

/* ============================================================================
 * Panel 7: Multimodal Attachments
 * ========================================================================== */

let selectedAttachmentId = null;
let attachmentPreviewSeq = 0;

function clearAttachmentPreview() {
  attachmentPreviewSeq += 1;
  selectedAttachmentId = null;
  byId("btn-att-reparse").disabled = true;
  byId("btn-att-delete").disabled = true;
  byId("att-preview-meta").replaceChildren();
  const imgWrap = byId("att-image-wrap");
  const imgEl = byId("att-image-preview");
  imgWrap.hidden = true;
  imgEl.removeAttribute("src");
  byId("att-text-preview").textContent = "选择附件查看解析正文。";
}

async function handleUploadAttachment() {
  const ctx = getContext();
  const fileInput = byId("att-file");
  const file = fileInput.files && fileInput.files[0];
  if (!file) {
    setStatus("请先选择待上传文件。", "warn");
    return;
  }

  const formData = new FormData();
  formData.append("file", file);
  if (ctx.subjectId) {
    formData.append("subject_id", ctx.subjectId);
  }
  const visibility = byId("att-visibility").value;
  if (visibility) {
    formData.append("visibility", visibility);
  }
  const ingestMode = byId("att-ingest-mode").value;
  if (ingestMode && ingestMode !== "auto") {
    formData.append("ingest_mode", ingestMode);
  }
  const parseMode = byId("att-parse-mode").value;
  if (parseMode) {
    formData.append("parse_mode", parseMode);
  }
  const uriHint = byId("att-uri-hint").value.trim();
  if (uriHint) {
    formData.append("uri_hint", uriHint);
  }
  const tags = byId("att-tags").value.trim();
  if (tags) {
    formData.append("tags", tags);
  }

  const res = await apiRequest("POST", "attachmentsList", {
    pathParams: { space_id: ctx.spaceId },
    formData,
  });

  const att = res.attachment || {};
  const uploadMeta = byId("att-upload-meta");
  uploadMeta.replaceChildren(
    badge(att.filename || file.name, "info"),
    badge(att.parse_status || "done", statusTone(att.parse_status || "done")),
    badge(`chunks=${res.chunk_count ?? 0}`, "muted")
  );
  if (res.deduplicated) {
    uploadMeta.appendChild(badge("deduplicated", "warn"));
  }

  fileInput.value = "";
  await handleLoadAttachments();
  if (att.id) {
    await handlePreviewAttachment(att.id);
  }
}

async function handleLoadAttachments() {
  const ctx = getContext();
  const data = await apiRequest("GET", "attachmentsList", {
    pathParams: { space_id: ctx.spaceId },
    query: {
      modality: byId("att-filter-modality").value,
      parse_status: byId("att-filter-status").value,
      limit: 100,
    },
  });
  const items = data.attachments || [];
  byId("att-count").textContent = String(items.length);
  if (selectedAttachmentId && !items.some((item) => item.id === selectedAttachmentId)) {
    clearAttachmentPreview();
  }

  const tbody = byId("att-table-body");
  tbody.replaceChildren();
  if (!items.length) {
    tbody.appendChild(emptyRow(5, "暂无附件"));
    return;
  }

  for (const att of items) {
    const tr = document.createElement("tr");

    const tdName = document.createElement("td");
    const nameLine = el("div", "", att.filename || shortId(att.id, 18));
    nameLine.title = att.id || "";
    const metaLine = el("div", "mono small muted", `${shortId(att.id, 14)} · ${att.visibility || "private"}`);
    tdName.append(nameLine, metaLine);

    const tdModality = document.createElement("td");
    tdModality.appendChild(badge(att.modality || "document", "info"));

    const tdStatus = document.createElement("td");
    tdStatus.appendChild(badge(att.parse_status || "pending", statusTone(att.parse_status)));
    if (att.pii_redacted) {
      tdStatus.append(document.createTextNode(" "), badge("pii_redacted", "warn"));
    }

    const tdSize = el("td", "mono", formatBytes(att.byte_size));

    const tdAct = el("td", "action-cell");
    const btnPreview = el("button", "btn btn-secondary btn-sm", "预览");
    btnPreview.type = "button";
    btnPreview.addEventListener("click", () => runAction(() => handlePreviewAttachment(att.id)));

    const btnReparse = el("button", "btn btn-secondary btn-sm", "重解析");
    btnReparse.type = "button";
    btnReparse.addEventListener("click", () => runAction(() => handleReparseAttachment(att.id)));

    const btnDelete = el("button", "btn btn-danger btn-sm", "删除");
    btnDelete.type = "button";
    btnDelete.addEventListener("click", () => runAction(() => handleDeleteAttachment(att.id)));

    tdAct.append(btnPreview, btnReparse, btnDelete);
    tr.append(tdName, tdModality, tdStatus, tdSize, tdAct);
    tbody.appendChild(tr);
  }
}

async function handlePreviewAttachment(attachmentId) {
  const seq = ++attachmentPreviewSeq;
  selectedAttachmentId = null;
  byId("btn-att-reparse").disabled = true;
  byId("btn-att-delete").disabled = true;

  const att = await apiRequest("GET", "attachmentGet", {
    pathParams: { attachment_id: attachmentId },
  });
  if (seq !== attachmentPreviewSeq) {
    return;
  }

  selectedAttachmentId = attachmentId;
  byId("btn-att-reparse").disabled = false;
  byId("btn-att-delete").disabled = false;

  const mime = normalizeMime(att.media_type);
  const meta = byId("att-preview-meta");
  meta.replaceChildren(
    badge(att.filename || shortId(att.id, 16), "info"),
    badge(att.modality || "document", "muted"),
    badge(mime || "application/octet-stream", "muted"),
    badge(att.parse_status || "pending", statusTone(att.parse_status)),
    badge(att.visibility || "private", statusTone(att.visibility)),
    badge(formatBytes(att.byte_size), "muted")
  );
  if (att.pii_redacted) {
    meta.appendChild(badge("pii_redacted", "warn"));
  }
  if (att.uri_path) {
    meta.appendChild(el("span", "mono small muted", att.uri_path));
  }

  const textPre = byId("att-text-preview");
  if (att.extracted_text) {
    textPre.textContent = att.extracted_text;
  } else if (att.summary_l0) {
    textPre.textContent = att.summary_l0;
  } else if (att.parse_error) {
    textPre.textContent = `解析失败：${att.parse_error}`;
  } else {
    textPre.textContent = "(暂无解析正文)";
  }

  const imgWrap = byId("att-image-wrap");
  const imgEl = byId("att-image-preview");
  imgWrap.hidden = true;
  imgEl.removeAttribute("src");

  if (!SAFE_RASTER_IMAGE_MIMES.has(mime)) {
    return;
  }

  const { blob, contentType } = await apiRequest("GET", "attachmentContent", {
    pathParams: { attachment_id: attachmentId },
    acceptBlob: true,
  });
  if (seq !== attachmentPreviewSeq) {
    return;
  }
  const respMime = normalizeMime(contentType);
  if (!SAFE_RASTER_IMAGE_MIMES.has(respMime)) {
    return;
  }
  const safeBlob = blob.type && normalizeMime(blob.type) === respMime
    ? blob
    : new Blob([blob], { type: respMime });
  const dataUrl = await readBlobAsSafeRasterDataUrl(safeBlob, respMime);
  if (seq !== attachmentPreviewSeq) {
    return;
  }
  imgEl.src = dataUrl;
  imgWrap.hidden = false;
}

async function handleReparseAttachment(attachmentId) {
  if (!attachmentId) {
    return;
  }
  await apiRequest("POST", "attachmentReparse", {
    pathParams: { attachment_id: attachmentId },
    body: { parse_mode: "sync" },
  });
  await handleLoadAttachments();
  if (selectedAttachmentId === attachmentId) {
    await handlePreviewAttachment(attachmentId);
  }
}

async function handleDeleteAttachment(attachmentId) {
  if (!attachmentId) {
    return;
  }
  await apiRequest("DELETE", "attachmentDelete", {
    pathParams: { attachment_id: attachmentId },
  });
  if (selectedAttachmentId === attachmentId) {
    clearAttachmentPreview();
  }
  await handleLoadAttachments();
}

/* ============================================================================
 * Panel 8: External Sync Connectors & Tombstone Ledger
 * ========================================================================== */

let selectedConnectorId = null;
let connectorCursorSeq = 0;

function clearSelectedConnector() {
  connectorCursorSeq += 1;
  selectedConnectorId = null;
  byId("btn-conn-delete-selected").disabled = true;
  byId("btn-cursors-load").disabled = true;
  byId("btn-tombstone-run").disabled = true;
  byId("conn-selected-meta").replaceChildren();
  byId("tombstone-result-meta").replaceChildren();
  byId("cursors-table-body").replaceChildren(emptyRow(5, "选择连接器查看同步游标"));
}

async function handleLoadConnectors() {
  const ctx = getContext();
  const data = await apiRequest("GET", "connectorsList", {
    pathParams: { space_id: ctx.spaceId },
    query: {
      kind: byId("conn-filter-kind").value,
      limit: 100,
    },
  });
  const connectors = data.connectors || [];
  byId("conn-count").textContent = String(connectors.length);
  if (selectedConnectorId && !connectors.some((conn) => conn.id === selectedConnectorId)) {
    clearSelectedConnector();
  }

  const tbody = byId("conn-table-body");
  tbody.replaceChildren();
  if (!connectors.length) {
    tbody.appendChild(emptyRow(7, "暂无连接器"));
    return;
  }

  for (const conn of connectors) {
    const tr = document.createElement("tr");

    const tdName = document.createElement("td");
    const nameLine = el("div", "", conn.name || shortId(conn.id, 18));
    nameLine.title = conn.id || "";
    const idLine = el("div", "mono small muted", shortId(conn.id, 16));
    tdName.append(nameLine, idLine);

    const tdKind = document.createElement("td");
    tdKind.appendChild(badge(conn.kind || "watch", "info"));

    const tdVis = document.createElement("td");
    tdVis.appendChild(badge(conn.visibility || "private", statusTone(conn.visibility)));

    const tdStatus = document.createElement("td");
    tdStatus.appendChild(badge(conn.status || "active", statusTone(conn.status)));

    const tdCred = document.createElement("td");
    tdCred.appendChild(badge(conn.credential_ref || "—", conn.credential_ref ? "info" : "muted"));

    const tdSync = document.createElement("td");
    tdSync.append(
      badge(`${conn.cursor_count ?? 0} cursors`, "muted"),
      el("div", "mono small muted", formatShortTime(conn.last_sync_at || conn.updated_at))
    );

    const tdAct = el("td", "action-cell");
    const btnCursors = el("button", "btn btn-secondary btn-sm", "游标");
    btnCursors.type = "button";
    btnCursors.addEventListener("click", () => runAction(() => handleSelectConnector(conn.id)));

    const btnDelete = el("button", "btn btn-danger btn-sm", "删除");
    btnDelete.type = "button";
    btnDelete.addEventListener("click", () => runAction(() => handleDeleteConnector(conn.id)));

    tdAct.append(btnCursors, btnDelete);
    tr.append(tdName, tdKind, tdVis, tdStatus, tdCred, tdSync, tdAct);
    tbody.appendChild(tr);
  }
}

async function handleSelectConnector(connectorId) {
  byId("tombstone-result-meta").replaceChildren();
  await handleLoadConnectorCursors(connectorId);
}

async function handleLoadConnectorCursors(targetConnectorId = null) {
  const connectorId = targetConnectorId || selectedConnectorId;
  if (!connectorId) {
    setStatus("请先选择连接器。", "warn");
    return;
  }
  const seq = ++connectorCursorSeq;
  if (targetConnectorId && targetConnectorId !== selectedConnectorId) {
    selectedConnectorId = null;
    byId("btn-conn-delete-selected").disabled = true;
    byId("btn-cursors-load").disabled = true;
    byId("btn-tombstone-run").disabled = true;
  }
  const [conn, data] = await Promise.all([
    apiRequest("GET", "connectorGet", { pathParams: { connector_id: connectorId } }),
    apiRequest("GET", "connectorCursors", {
      pathParams: { connector_id: connectorId },
      query: {
        status: byId("cursor-filter-status").value,
        limit: 200,
      },
    }),
  ]);
  if (seq !== connectorCursorSeq) {
    return;
  }
  selectedConnectorId = connectorId;
  byId("btn-conn-delete-selected").disabled = false;
  byId("btn-cursors-load").disabled = false;
  byId("btn-tombstone-run").disabled = false;

  const meta = byId("conn-selected-meta");
  meta.replaceChildren(
    badge(conn.name || shortId(conn.id, 16), "info"),
    badge(conn.kind || "watch", "muted"),
    badge(conn.status || "active", statusTone(conn.status)),
    badge(conn.credential_ref || "—", "muted"),
    badge(`total=${data.total ?? (data.cursors || []).length}`, "muted")
  );
  if (conn.last_error) {
    meta.appendChild(badge(shortId(conn.last_error, 40), "danger"));
  }

  const cursors = data.cursors || [];
  const tbody = byId("cursors-table-body");
  tbody.replaceChildren();
  if (!cursors.length) {
    tbody.appendChild(emptyRow(5, "暂无同步游标"));
    return;
  }

  for (const cur of cursors) {
    const tr = document.createElement("tr");

    const tdExt = el("td", "mono", cur.external_id || "");
    tdExt.title = cur.external_id || "";

    const tdStatus = document.createElement("td");
    tdStatus.appendChild(badge(cur.status || "active", statusTone(cur.status)));

    const tdSha = el("td", "mono", cur.content_sha256 ? shortId(cur.content_sha256, 12) : "—");
    tdSha.title = cur.content_sha256 || "";

    const tdRef = document.createElement("td");
    const refs = [];
    if (cur.resource_id) {
      refs.push(badge(`res:${shortId(cur.resource_id, 10)}`, "muted"));
    }
    if (cur.attachment_id) {
      refs.push(badge(`att:${shortId(cur.attachment_id, 10)}`, "info"));
    }
    if (!refs.length && cur.source_id) {
      refs.push(badge(`src:${shortId(cur.source_id, 10)}`, "muted"));
    }
    if (!refs.length) {
      tdRef.appendChild(el("span", "muted", "—"));
    } else {
      for (let i = 0; i < refs.length; i += 1) {
        if (i > 0) {
          tdRef.appendChild(document.createTextNode(" "));
        }
        tdRef.appendChild(refs[i]);
      }
    }

    const tdAct = el("td", "action-cell");
    if (cur.status !== "tombstoned") {
      const btnTomb = el("button", "btn btn-danger btn-sm", "删源");
      btnTomb.type = "button";
      btnTomb.addEventListener("click", () =>
        runAction(() => handleTombstoneExternalIds(connectorId, [cur.external_id]))
      );
      tdAct.appendChild(btnTomb);
    } else {
      tdAct.appendChild(badge("已删源", "muted"));
    }

    tr.append(tdExt, tdStatus, tdSha, tdRef, tdAct);
    tbody.appendChild(tr);
  }
}

async function handleTombstoneExternalIds(connectorId, externalIds) {
  if (!connectorId) {
    setStatus("请先选择连接器。", "warn");
    return;
  }
  const cleanIds = externalIds.map((item) => String(item || "").trim()).filter(Boolean);
  if (!cleanIds.length) {
    setStatus("请输入待删源的 external_id。", "warn");
    return;
  }
  const reason = byId("tombstone-reason").value.trim() || "upstream_deleted";
  const res = await apiRequest("POST", "connectorTombstone", {
    pathParams: { connector_id: connectorId },
    body: { external_ids: cleanIds, reason },
  });

  if (selectedConnectorId === connectorId) {
    byId("tombstone-result-meta").replaceChildren(
      badge(`cursors=${res.tombstoned_cursors ?? 0}`, "ok"),
      badge(`resources=${res.deleted_resources ?? 0}`, "muted"),
      badge(`attachments=${res.deleted_attachments ?? 0}`, "muted"),
      badge(`memories=${res.invalidated_memories ?? 0}`, "muted"),
      badge(`retracted=${res.retracted_observations ?? 0}`, "warn")
    );
    await Promise.all([handleLoadConnectors(), handleLoadConnectorCursors(connectorId)]);
  } else {
    await handleLoadConnectors();
  }
}

async function handleDeleteConnector(connectorId) {
  if (!connectorId) {
    return;
  }
  await apiRequest("DELETE", "connectorDelete", {
    pathParams: { connector_id: connectorId },
  });
  if (selectedConnectorId === connectorId) {
    clearSelectedConnector();
  }
  await handleLoadConnectors();
}

/* ============================================================================
 * Bootstrap Wiring
 * ========================================================================== */

function bindEvents() {
  byId("btn-health").addEventListener("click", () => runAction(pingHealth));

  // Panel 1: Explore / Recall / Reflect / Archive
  byId("btn-uri-ls").addEventListener("click", () => runAction(handleUriLs));
  byId("btn-uri-read").addEventListener("click", () => runAction(handleUriRead));
  byId("btn-recall").addEventListener("click", () => runAction(handleRecall));
  byId("btn-reflect").addEventListener("click", () => runAction(handleReflect));
  byId("btn-archive").addEventListener("click", () => runAction(handleArchive));
  byId("btn-load-memory").addEventListener("click", () => runAction(handleLoadMemory));
  byId("btn-save-memory").addEventListener("click", () => runAction(handleSaveMemory));
  byId("btn-rollback-memory").addEventListener("click", () => runAction(handleRollbackMemory));
  byId("btn-reextract-dry").addEventListener("click", () => runAction(() => handleReExtract(true)));
  byId("btn-reextract-run").addEventListener("click", () => runAction(() => handleReExtract(false)));

  // Panel 2: Reviews & Space Policy
  byId("btn-save-policy").addEventListener("click", () => runAction(handleSavePolicy));
  byId("btn-load-reviews").addEventListener("click", () => runAction(handleLoadReviews));

  // Panel 3: Slots & 4-Tier ACL
  byId("btn-load-slots").addEventListener("click", () => runAction(handleLoadSlots));
  byId("btn-upsert-slot").addEventListener("click", () => runAction(handleUpsertSlot));
  byId("btn-load-acl").addEventListener("click", () => runAction(handleLoadAcl));
  byId("btn-grant-acl").addEventListener("click", () => runAction(handleGrantAcl));
  byId("btn-create-scoped-key").addEventListener("click", () => runAction(handleCreateScopedKey));
  byId("btn-load-scoped-keys").addEventListener("click", () => runAction(handleLoadScopedKeys));

  // Panel 4: Entity Light Graph & Mermaid
  byId("btn-load-graph").addEventListener("click", () => runAction(handleLoadGraph));
  byId("btn-copy-mermaid").addEventListener("click", () => runAction(handleCopyMermaid));

  // Panel 5: RTBF Erasure & Signed Certificates
  byId("btn-erasure-dry-run").addEventListener("click", () => runAction(() => handleErasure(true)));
  byId("erasure-confirm-check").addEventListener("change", (ev) => {
    byId("btn-erasure-execute").disabled = !ev.target.checked;
  });
  byId("btn-erasure-execute").addEventListener("click", () => runAction(() => handleErasure(false)));
  byId("btn-load-erasure-requests").addEventListener("click", () => runAction(handleLoadErasureRequests));

  // Panel 6: Tenant Quotas, Usage & /metrics
  byId("btn-load-quotas").addEventListener("click", () => runAction(handleLoadQuotas));
  byId("btn-save-quotas").addEventListener("click", () => runAction(handleSaveQuotas));
  byId("btn-load-usage").addEventListener("click", () => runAction(handleLoadUsage));
  byId("btn-load-metrics").addEventListener("click", () => runAction(handleLoadMetrics));

  // Panel 7: Multimodal Attachments
  byId("btn-att-upload").addEventListener("click", () => runAction(handleUploadAttachment));
  byId("btn-att-load").addEventListener("click", () => runAction(handleLoadAttachments));
  byId("btn-att-reparse").addEventListener("click", () =>
    runAction(() => handleReparseAttachment(selectedAttachmentId))
  );
  byId("btn-att-delete").addEventListener("click", () =>
    runAction(() => handleDeleteAttachment(selectedAttachmentId))
  );

  // Panel 8: External Sync Connectors & Tombstones
  byId("btn-conn-load").addEventListener("click", () => runAction(handleLoadConnectors));
  byId("btn-cursors-load").addEventListener("click", () => runAction(handleLoadConnectorCursors));
  byId("btn-conn-delete-selected").addEventListener("click", () =>
    runAction(() => handleDeleteConnector(selectedConnectorId))
  );
  byId("btn-tombstone-run").addEventListener("click", () =>
    runAction(async () => {
      const extInput = byId("tombstone-external-id");
      const extId = extInput.value.trim();
      await handleTombstoneExternalIds(selectedConnectorId, extId ? [extId] : []);
      if (extId) {
        extInput.value = "";
      }
    })
  );
}

document.addEventListener("DOMContentLoaded", () => {
  initThemeAndSession();
  initTabs();
  bindEvents();
  runAction(pingHealth);
});

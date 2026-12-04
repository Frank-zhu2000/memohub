/**
 * Ultra-thin zero-dependency OpenCode native ESM plugin for MemoHub Core REST API.
 * Uses only standard Web fetch + AbortSignal.timeout with strict Fail-Open error handling.
 */

function parseEnvInt(raw, fallback, minValue) {
  if (raw === undefined || raw === null) {
    return fallback;
  }
  const trimmed = String(raw).trim();
  if (!trimmed) {
    return fallback;
  }
  const parsed = Number.parseInt(trimmed, 10);
  if (Number.isNaN(parsed)) {
    return fallback;
  }
  return Math.max(parsed, minValue);
}

function cleanStr(raw, fallback) {
  if (raw === undefined || raw === null) {
    return fallback;
  }
  const trimmed = String(raw).trim();
  return trimmed || fallback;
}

export function loadConfig(env = process.env) {
  const src = env && typeof env === "object" ? env : {};
  return {
    baseUrl: cleanStr(src.MEMOHUB_URL, "http://127.0.0.1:8765").replace(/\/+$/, "") ||
      "http://127.0.0.1:8765",
    tenantId: cleanStr(src.MEMOHUB_TENANT_ID, "local"),
    spaceId: cleanStr(src.MEMOHUB_SPACE_ID, "personal:owner"),
    userId: cleanStr(src.MEMOHUB_USER_ID, "owner"),
    agentId: cleanStr(src.MEMOHUB_AGENT_ID, "opencode"),
    apiKey: cleanStr(src.MEMOHUB_API_KEY, ""),
    timeoutMs: parseEnvInt(src.MEMOHUB_HOOK_TIMEOUT_MS, 1500, 1),
    recallBudgetTokens: parseEnvInt(src.MEMOHUB_HOOK_RECALL_BUDGET_TOKENS, 1024, 1),
    minPromptLen: parseEnvInt(src.MEMOHUB_HOOK_MIN_PROMPT_LEN, 4, 0),
    stopMaxChars: parseEnvInt(src.MEMOHUB_HOOK_STOP_MAX_CHARS, 4000, 1),
    debug: cleanStr(src.MEMOHUB_HOOK_DEBUG, "") === "1",
  };
}

function redactSecret(text, secret) {
  if (!secret) {
    return text;
  }
  return String(text).split(secret).join("[REDACTED]");
}

function logDebug(cfg, err) {
  if (!cfg.debug) {
    return;
  }
  try {
    const raw = err instanceof Error ? `${err.name}: ${err.message}` : String(err);
    console.error(`[memohub-opencode] ${redactSecret(raw, cfg.apiKey)}`);
  } catch {
    // Strict Fail-Open
  }
}

function validateBaseUrl(baseUrl) {
  const parsed = new URL(baseUrl);
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(`Unsupported MEMOHUB_URL protocol: ${parsed.protocol}`);
  }
}

function extractBlockText(rawContent) {
  if (typeof rawContent === "string") {
    return rawContent.trim();
  }
  if (Array.isArray(rawContent)) {
    const parts = [];
    for (const block of rawContent) {
      if (typeof block === "string") {
        const s = block.trim();
        if (s) parts.push(s);
      } else if (block && typeof block === "object") {
        const blockType = block.type;
        if (
          (blockType === undefined ||
            blockType === null ||
            blockType === "text" ||
            blockType === "input_text" ||
            blockType === "output_text") &&
          typeof block.text === "string"
        ) {
          const s = block.text.trim();
          if (s) parts.push(s);
        }
      }
    }
    return parts.join("\n");
  }
  return "";
}

function extractLastUserMessage(messages) {
  if (!Array.isArray(messages)) {
    return "";
  }
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const msg = messages[i];
    if (msg && typeof msg === "object" && msg.role === "user") {
      const text = extractBlockText(msg.content ?? msg.text);
      if (text) {
        return text;
      }
    }
  }
  return "";
}

function boundRecentTurns(turns, maxChars) {
  if (!Array.isArray(turns) || turns.length === 0 || maxChars <= 0) {
    return "";
  }
  const selected = [];
  let totalLen = 0;
  for (let i = turns.length - 1; i >= 0; i -= 1) {
    const turn = turns[i];
    const sep = selected.length > 0 ? 1 : 0;
    if (totalLen + sep + turn.length <= maxChars) {
      selected.push(turn);
      totalLen += sep + turn.length;
    } else {
      if (selected.length === 0) {
        selected.push(turn.slice(0, maxChars));
      }
      break;
    }
  }
  selected.reverse();
  return selected.join("\n");
}

function formatProfileBlock(profile) {
  if (!profile || typeof profile !== "object") {
    return "";
  }
  const staticFacts = Array.isArray(profile.static_facts)
    ? profile.static_facts.map((x) => String(x ?? "").trim()).filter(Boolean)
    : [];
  const dynamicCtx = Array.isArray(profile.dynamic_context)
    ? profile.dynamic_context.map((x) => String(x ?? "").trim()).filter(Boolean)
    : [];
  if (staticFacts.length === 0 && dynamicCtx.length === 0) {
    return "";
  }
  const lines = ["<memohub_profile>"];
  if (staticFacts.length > 0) {
    lines.push(`Static: ${staticFacts.join("; ")}`);
  }
  if (dynamicCtx.length > 0) {
    lines.push(`Dynamic: ${dynamicCtx.join("; ")}`);
  }
  lines.push("</memohub_profile>");
  return lines.join("\n");
}

function formatRecallBlock(items) {
  if (!Array.isArray(items) || items.length === 0) {
    return "";
  }
  const bullets = [];
  for (const item of items.slice(0, 5)) {
    if (!item || typeof item !== "object") {
      continue;
    }
    const uri = item.uri_path !== undefined && item.uri_path !== null ? String(item.uri_path) : "";
    const text = item.text !== undefined && item.text !== null ? String(item.text).trim() : "";
    if (text) {
      bullets.push(`- [${uri}] ${text}`);
    }
  }
  if (bullets.length === 0) {
    return "";
  }
  return `<memohub_recall>\n${bullets.join("\n")}\n</memohub_recall>`;
}

export function createMemoHubPlugin(options = {}) {
  const baseCfg = loadConfig(options.env ?? process.env);
  const cfg = {
    ...baseCfg,
    ...(options.baseUrl !== undefined
      ? { baseUrl: cleanStr(options.baseUrl, baseCfg.baseUrl).replace(/\/+$/, "") }
      : {}),
    ...(options.tenantId !== undefined ? { tenantId: cleanStr(options.tenantId, baseCfg.tenantId) } : {}),
    ...(options.spaceId !== undefined ? { spaceId: cleanStr(options.spaceId, baseCfg.spaceId) } : {}),
    ...(options.userId !== undefined ? { userId: cleanStr(options.userId, baseCfg.userId) } : {}),
    ...(options.agentId !== undefined ? { agentId: cleanStr(options.agentId, baseCfg.agentId) } : {}),
    ...(options.apiKey !== undefined ? { apiKey: cleanStr(options.apiKey, "") } : {}),
    ...(options.timeoutMs !== undefined
      ? { timeoutMs: parseEnvInt(options.timeoutMs, baseCfg.timeoutMs, 1) }
      : {}),
    ...(options.recallBudgetTokens !== undefined
      ? { recallBudgetTokens: parseEnvInt(options.recallBudgetTokens, baseCfg.recallBudgetTokens, 1) }
      : {}),
    ...(options.minPromptLen !== undefined
      ? { minPromptLen: parseEnvInt(options.minPromptLen, baseCfg.minPromptLen, 0) }
      : {}),
    ...(options.stopMaxChars !== undefined
      ? { stopMaxChars: parseEnvInt(options.stopMaxChars, baseCfg.stopMaxChars, 1) }
      : {}),
    ...(options.debug !== undefined ? { debug: Boolean(options.debug) } : {}),
  };

  const fetchFn = options.fetchImpl ?? globalThis.fetch;

  async function requestJson(method, path, payload, userOverride) {
    validateBaseUrl(cfg.baseUrl);
    const headers = {
      Accept: "application/json",
      "X-Tenant-Id": cfg.tenantId,
      "X-User-Id": userOverride || cfg.userId,
      "X-Agent-Id": cfg.agentId,
    };
    if (cfg.apiKey) {
      headers.Authorization = `Bearer ${cfg.apiKey}`;
    }
    const init = {
      method,
      headers,
      signal: AbortSignal.timeout(cfg.timeoutMs),
    };
    if (payload !== undefined) {
      headers["Content-Type"] = "application/json; charset=utf-8";
      init.body = JSON.stringify(payload);
    }
    const resp = await fetchFn(`${cfg.baseUrl}${path}`, init);
    if (!resp.ok) {
      try {
        await resp.body?.cancel?.();
      } catch {
        // Ignore body cancel errors while releasing socket
      }
      throw new Error(`MemoHub HTTP ${resp.status}`);
    }
    const rawText = (await resp.text()).trim();
    const data = rawText ? JSON.parse(rawText) : {};
    return { status: resp.status, data };
  }

  const plugin = {
    name: "memohub-memory",

    async beforePrompt(params = {}) {
      try {
        const opts = params && typeof params === "object" ? params : {};
        const { prompt = "", spaceId, userId } = opts;
        const targetSpace = cleanStr(spaceId, cfg.spaceId);
        const targetUser = cleanStr(userId, cfg.userId);
        const encSpace = encodeURIComponent(targetSpace);
        const encUser = encodeURIComponent(targetUser);

        const fetchProfile = async () => {
          try {
            const profResp = await requestJson(
              "GET",
              `/v1/spaces/${encSpace}/profile/${encUser}`,
              undefined,
              targetUser,
            );
            if (profResp.data && typeof profResp.data === "object") {
              return profResp.data;
            }
          } catch (err) {
            logDebug(cfg, err);
          }
          return null;
        };

        const cleanPrompt = typeof prompt === "string" ? prompt.trim() : "";
        const shouldRecall = Boolean(
          cleanPrompt && !cleanPrompt.startsWith("/") && cleanPrompt.length >= cfg.minPromptLen,
        );

        const fetchRecall = async () => {
          if (!shouldRecall) {
            return [];
          }
          try {
            const recallResp = await requestJson(
              "POST",
              `/v1/spaces/${encSpace}/recall`,
              {
                query: cleanPrompt,
                subject_id: targetUser,
                budget_tokens: cfg.recallBudgetTokens,
                top_k: 5,
                include_profile: false,
              },
              targetUser,
            );
            if (recallResp.data && Array.isArray(recallResp.data.items)) {
              return recallResp.data.items;
            }
          } catch (err) {
            logDebug(cfg, err);
          }
          return [];
        };

        const [profile, items] = await Promise.all([fetchProfile(), fetchRecall()]);

        const blocks = [formatProfileBlock(profile), formatRecallBlock(items)].filter(Boolean);
        return {
          additionalContext: blocks.join("\n\n"),
          profile,
          items,
        };
      } catch (err) {
        logDebug(cfg, err);
        return { additionalContext: "", profile: null, items: [] };
      }
    },

    async afterTurn(params = {}) {
      try {
        const opts = params && typeof params === "object" ? params : {};
        const {
          userMessage = "",
          assistantMessage = "",
          messages = [],
          sessionId = "",
          spaceId,
          userId,
        } = opts;
        const targetSpace = cleanStr(spaceId, cfg.spaceId);
        const targetUser = cleanStr(userId, cfg.userId);
        const turns = [];

        if (Array.isArray(messages) && messages.length > 0) {
          for (const msg of messages) {
            if (!msg || typeof msg !== "object") {
              continue;
            }
            const role = msg.role;
            if (role !== "user" && role !== "assistant") {
              continue;
            }
            const text = extractBlockText(msg.content ?? msg.text);
            if (text) {
              turns.push(`${role}: ${text}`);
            }
          }
        } else {
          const u = extractBlockText(userMessage);
          const a = extractBlockText(assistantMessage);
          if (u) turns.push(`user: ${u}`);
          if (a) turns.push(`assistant: ${a}`);
        }

        const content = boundRecentTurns(turns, cfg.stopMaxChars);
        if (!content) {
          return { retained: false };
        }

        const metadata = { harness: "opencode" };
        const cleanSession = cleanStr(sessionId, "");
        if (cleanSession) {
          metadata.session_id = cleanSession;
        }

        const encSpace = encodeURIComponent(targetSpace);
        const resp = await requestJson(
          "POST",
          `/v1/spaces/${encSpace}/retain`,
          {
            content,
            kind: "conversation",
            subject_id: targetUser,
            metadata,
          },
          targetUser,
        );
        return { retained: true, status: resp.status };
      } catch (err) {
        logDebug(cfg, err);
        return { retained: false };
      }
    },

    "experimental.chat.system.transform": async (input = {}, output = {}) => {
      try {
        const prompt =
          (typeof input?.prompt === "string" && input.prompt) ||
          (typeof input?.userPrompt === "string" && input.userPrompt) ||
          (typeof input?.text === "string" && input.text) ||
          extractLastUserMessage(input?.messages) ||
          "";
        const res = await plugin.beforePrompt({
          prompt,
          spaceId: input?.spaceId,
          userId: input?.userId,
        });
        if (res.additionalContext && output && typeof output === "object") {
          if (Array.isArray(output.system)) {
            output.system.push(res.additionalContext);
          } else if (typeof output.system === "string") {
            output.system = output.system
              ? `${output.system}\n\n${res.additionalContext}`
              : res.additionalContext;
          } else {
            output.system = [res.additionalContext];
          }
        }
      } catch (err) {
        logDebug(cfg, err);
      }
      return output;
    },
  };

  return plugin;
}

export default createMemoHubPlugin;

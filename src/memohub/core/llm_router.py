"""OpenAI-compatible router for required Cloud Small LLM & Commercial Embedding."""

from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from memohub.config import Settings
from memohub.core.quota_cost import emit_captured_usage, extract_openai_usage
from memohub.exceptions import ConfigurationError, EmbeddingDimensionError
from memohub.models import (
    ConsolidationResult,
    ExtractionResult,
    ReflectSynthesisResult,
    utc_now,
)

logger = logging.getLogger(__name__)

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*)```", re.IGNORECASE)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_FACT_TYPE_ALIASES: dict[str, str] = {
    "world": "world",
    "fact": "world",
    "facts": "world",
    "entity": "world",
    "entities": "world",
    "profile": "world",
    "experience": "experience",
    "experiences": "experience",
    "event": "experience",
    "events": "experience",
    "episode": "experience",
    "preference": "preference",
    "preferences": "preference",
    "pref": "preference",
    "habit": "preference",
    "habits": "preference",
    "procedure": "procedure",
    "procedures": "procedure",
    "workflow": "procedure",
    "process": "procedure",
    "rule": "procedure",
    "rules": "procedure",
}


def _coerce_int_indices(raw: Any) -> list[int]:
    """Coerce LLM 1-based index lists while silently dropping non-integer hallucinations."""
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    for item in raw:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            if item > 0:
                out.append(item)
        elif isinstance(item, str) and item.strip().isdigit():
            val = int(item.strip())
            if val > 0:
                out.append(val)
    return out


def _coerce_strict_int_indices(raw: Any) -> list[int]:
    """Parse strictly positive int 1-based indices, rejecting bools, strings, and non-positives."""
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if isinstance(item, int) and not isinstance(item, bool) and item > 0 and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _coerce_entities(raw: Any, *, max_entities: int = 8) -> list[str]:
    """Parse optional entity string arrays: strip, drop empty/non-strings, dedupe, cap at 8."""
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
        if len(out) >= max_entities:
            break
    return out


def _is_loopback_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def _host_matches_no_proxy(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    if not host:
        return False
    host_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        host_ip = ipaddress.ip_address(host)
    except ValueError:
        host_ip = None

    raw = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    for raw_entry in raw.split(","):
        entry = raw_entry.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        if "/" in entry:
            if host_ip is not None:
                try:
                    network = ipaddress.ip_network(entry, strict=False)
                except ValueError:
                    continue
                if host_ip.version == network.version and host_ip in network:
                    return True
            continue
        if entry.startswith("[") and "]" in entry:
            entry = entry[1 : entry.index("]")]
        elif ":" in entry and entry.count(":") == 1:
            entry = entry.split(":", 1)[0]
        if entry.startswith("."):
            if host == entry[1:] or host.endswith(entry):
                return True
        elif host == entry or host.endswith(f".{entry}"):
            return True
    return False


def _create_async_client(
    url: str,
    *,
    timeout: float,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Build an httpx.AsyncClient resilient to loopback proxies and malformed CIDR NO_PROXY."""
    if transport is not None:
        return httpx.AsyncClient(timeout=timeout, transport=transport, trust_env=False)
    if _is_loopback_url(url):
        return httpx.AsyncClient(timeout=timeout, trust_env=False)
    try:
        return httpx.AsyncClient(timeout=timeout, trust_env=True)
    except httpx.InvalidURL:
        # Windows proxy tools often set CIDR entries like `::1/128` in NO_PROXY which httpx rejects.
        if _host_matches_no_proxy(url):
            return httpx.AsyncClient(timeout=timeout, trust_env=False)
        scheme = urlsplit(url).scheme.lower()
        proxy_url = (
            os.environ.get("HTTPS_PROXY")
            or os.environ.get("https_proxy")
            or os.environ.get("ALL_PROXY")
            or os.environ.get("all_proxy")
            if scheme == "https"
            else os.environ.get("HTTP_PROXY")
            or os.environ.get("http_proxy")
            or os.environ.get("ALL_PROXY")
            or os.environ.get("all_proxy")
        )
        if proxy_url and proxy_url.strip():
            return httpx.AsyncClient(timeout=timeout, proxy=proxy_url.strip(), trust_env=False)
        return httpx.AsyncClient(timeout=timeout, trust_env=False)

_EXTRACTION_SYSTEM_PROMPT = """\
You are a precision memory extraction engine for MemoHub.
Given a reference timestamp (ISO-8601 UTC), a numbered list of existing active facts `[i] <text>`,
and a new conversation/note snippet, output ONLY a strict JSON object with these keys:
- "add": array of new atomic fact objects, each with:
  - "text": concise, self-contained factual statement (no unresolved pronouns)
  - "summary_l0": one-line summary (<= 80 characters)
  - "fact_type": one of "world", "experience", "preference", "procedure"
  - "uri_subpath": short subpath such as "preferences", "experiences", "procedures", "entities"
  - "valid_from": ISO-8601 UTC timestamp string (or null). Resolve relative CN/EN expressions
    ("今天", "昨天", "前天", "上周", "上个月", "today", "yesterday", "last week")
    against reference_time.
  - "valid_to": optional ISO-8601 UTC timestamp string (or null) ONLY for temporary/time-bounded
    events (e.g., maintenance windows, travel dates, temporary freezes) indicating when the fact
    expires automatically.
  - "speaker_role": optional one of "user", "assistant", "system". Explicitly extract confirmed
    decisions, solutions, and SOPs stated by the assistant/agent as first-class facts with
    "speaker_role": "assistant".
  - "confidence": float between 0.0 and 1.0
  - "supersedes_indices": array of 1-based integers from the provided existing facts list
    that this new fact updates or contradicts. NEVER invent indices or IDs not in the list.
  - "entities": optional array of up to 8 key proper nouns, projects, services, tools, people,
    or core concepts mentioned in this fact (preserved in the original language).
  - "entity_types": optional object mapping entity names to ontology types
    (e.g. {"PG16": "database"}).
  - "entity_aliases": optional object mapping canonical entity names to arrays of alias strings.
  - "causal_parent_indices": optional array of 1-based integers from the provided existing
    facts list `[1]..[N]` that directly caused or motivated this new fact. NEVER invent
    indices or IDs not in the list.
  - "relation_links": optional array of typed relation edges to existing `[1]..[N]` facts:
    {"target_index": int, "link_type": "causal"|"extends"|"derives"|"supersedes",
     "confidence": float}.
- "invalidate_indices": array of 1-based integers from the provided existing facts list
  that are no longer valid.
- "profile_static": array of durable long-term user attributes/preferences inferred or stated.
- "profile_dynamic": array of current short-term goals, projects, or active context.
- "slot_proposals": optional array of structured slot update proposals when the conversation
  explicitly contradicts or updates an item in the provided `existing_active_slots` list
  `[S1]..[SK]`. Each proposal object has:
  - "slot_index": 1-based integer matching `[Sk]` (NEVER invent indices not in the list)
  - "proposed_value": new JSON value matching the slot's type
  - "reason": short explanation for the proposed change
  - "confidence": float between 0.0 and 1.0

Language rule: Preserve the original language and exact proper nouns, code tokens, file paths,
and identifiers from the input (output Chinese facts in Chinese and English facts in English;
never translate Chinese input into English or vice versa).

Return ONLY raw valid JSON matching this schema with no commentary."""

_CONSOLIDATION_SYSTEM_PROMPT = """\
You are a precision memory consolidation engine for MemoHub.
Given a numbered list of active L1 facts `[1]..[N]` belonging to a SINGLE visibility bucket
(and optional existing observations for continuity), synthesize concise, high-signal L2
observations that summarize durable patterns, decisions, preferences, or architecture themes
supported by those facts.

Output ONLY a strict JSON object with this schema:
- "observations": array of synthesized observation objects (typically 1 concise observation;
  return an empty array [] if the facts cannot be meaningfully consolidated), each with:
  - "action": one of "create", "corroborate", "refine", "correct" (default "create").
    Use "corroborate" when existing observation [Ok] is confirmed by additional facts,
    "refine" when [Ok] should be enriched/tightened, "correct" when [Ok] is contradicted,
    or "create" for a brand-new pattern.
  - "target_observation_index": optional 1-based integer matching existing observation `[O1]..[OK]`
    when action is "corroborate", "refine", or "correct". NEVER invent indices.
  - "text": concise, self-contained synthesized observation grounded strictly in the provided facts
  - "summary_l0": one-line summary (<= 80 characters)
  - "parent_indices": array of 1-based integers from `[1]..[N]` indicating which provided facts
    support this observation. NEVER invent indices, IDs, or facts not present in the input list.
  - "confidence": float between 0.0 and 1.0

Language rule: Preserve the original language and exact proper nouns, code tokens, file paths,
and identifiers from the input (output Chinese observations in Chinese and English observations
in English; never translate Chinese input into English or vice versa).

Return ONLY raw valid JSON matching this schema with no commentary."""

_REFLECT_SYSTEM_PROMPT = """\
You are a precision memory synthesis and question-answering engine for MemoHub.
Given a user question and a numbered list of authorized evidence entries `[1]..[M]`
(including profile entries, structured slots, recalled facts, consolidated observations,
and raw source excerpts), synthesize a concise, accurate answer grounded STRICTLY in the
provided evidence.

Output ONLY a strict JSON object with these keys:
- "answer": clear, self-contained answer grounded strictly in the provided evidence entries
  (NEVER invent ungrounded facts, entities, or claims outside `[1]..[M]`)
- "cited_indices": array of 1-based integers from `[1]..[M]` identifying every evidence entry
  that supports your answer. NEVER invent indices or IDs not present in `[1]..[M]`.
- "confidence": float between 0.0 and 1.0 reflecting evidence support

Language rule: Preserve the original language (Chinese or English) and exact proper nouns,
code tokens, file paths, and identifiers from the question and evidence (answer Chinese
questions in Chinese and English questions in English; never translate proper nouns).

Return ONLY raw valid JSON matching this schema with no commentary."""


def _parse_chat_json_content(body: Any) -> Any:
    """Extract and tolerantly parse JSON content from an OpenAI-compatible chat completion body."""
    choices = body.get("choices") or [] if isinstance(body, dict) else []
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ValueError("Invalid /chat/completions response: missing choices")
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise ValueError("LLM returned empty choice message")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Invalid /chat/completions response: empty message content")

    text = content.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        cleaned = _strip_json_fences(text)
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            start = cleaned.find("{")
            end = cleaned.rfind("}")
            if start != -1 and end > start:
                try:
                    return json.loads(cleaned[start : end + 1])
                except json.JSONDecodeError as inner_exc:
                    raise ValueError(f"LLM returned invalid JSON: {inner_exc}") from inner_exc
            raise ValueError(f"LLM returned invalid JSON: {exc}") from exc


def _normalize_consolidation_payload(payload: Any) -> dict[str, Any]:
    """Tolerantly normalize LLM consolidation JSON while validating strict integer indices."""
    if not isinstance(payload, dict):
        raise ValueError("LLM consolidation response must be a JSON object")

    raw_obs = payload.get("observations")
    if raw_obs is None:
        raw_obs = []
    if not isinstance(raw_obs, list):
        raise ValueError("LLM consolidation field 'observations' must be a JSON array")

    cleaned_observations: list[dict[str, Any]] = []
    for raw_item in raw_obs:
        if not isinstance(raw_item, dict):
            continue
        raw_text = raw_item.get("text")
        if not isinstance(raw_text, str):
            continue
        text = raw_text.strip()
        if not text:
            continue
        raw_summary = raw_item.get("summary_l0")
        summary_l0 = raw_summary.strip() if isinstance(raw_summary, str) else ""
        parent_indices = _coerce_strict_int_indices(raw_item.get("parent_indices"))

        raw_conf = raw_item.get("confidence")
        if raw_conf is None or isinstance(raw_conf, bool):
            confidence = 0.85
        else:
            try:
                val = float(raw_conf)
                confidence = max(0.0, min(1.0, val)) if math.isfinite(val) else 0.85
            except (TypeError, ValueError):
                confidence = 0.85

        raw_action = raw_item.get("action")
        action = (
            raw_action.strip().lower()
            if isinstance(raw_action, str)
            and raw_action.strip().lower() in {"create", "corroborate", "refine", "correct"}
            else "create"
        )
        raw_target = raw_item.get("target_observation_index")
        target_obs_idx: int | None = None
        if isinstance(raw_target, int) and not isinstance(raw_target, bool) and raw_target > 0:
            target_obs_idx = raw_target
        elif isinstance(raw_target, str):
            stripped_t = raw_target.strip().upper()
            if stripped_t.startswith("O"):
                stripped_t = stripped_t[1:]
            if stripped_t.isdigit() and int(stripped_t) > 0:
                target_obs_idx = int(stripped_t)
        raw_track = raw_item.get("track")
        track = (
            raw_track.strip().lower()
            if isinstance(raw_track, str)
            and raw_track.strip().lower() in {"observation", "procedure"}
            else "observation"
        )

        cleaned_observations.append(
            {
                "text": text,
                "summary_l0": summary_l0,
                "parent_indices": parent_indices,
                "confidence": confidence,
                "action": action,
                "target_observation_index": target_obs_idx,
                "track": track,
            }
        )

    return {"observations": cleaned_observations}


def _normalize_reflect_payload(payload: Any) -> dict[str, Any]:
    """Tolerantly normalize LLM Reflect Q&A JSON with strict integer cited_indices."""
    if not isinstance(payload, dict):
        raise ValueError("LLM reflect response must be a JSON object")

    raw_answer = payload.get("answer")
    if not isinstance(raw_answer, str) or not raw_answer.strip():
        raise ValueError("LLM reflect response missing non-empty 'answer' string")
    answer = raw_answer.strip()

    cited_indices = _coerce_strict_int_indices(payload.get("cited_indices"))

    raw_conf = payload.get("confidence")
    if raw_conf is None or isinstance(raw_conf, bool):
        confidence = 0.85
    else:
        try:
            val = float(raw_conf)
            confidence = max(0.0, min(1.0, val)) if math.isfinite(val) else 0.85
        except (TypeError, ValueError):
            confidence = 0.85

    return {
        "answer": answer,
        "cited_indices": cited_indices,
        "confidence": confidence,
    }


def _strip_json_fences(raw: str) -> str:
    """Strip an anchored outer markdown code fence around JSON output."""
    text = raw.strip()
    match = _FENCED_JSON_RE.fullmatch(text)
    if match:
        return match.group(1).strip()
    return text


def _coerce_slot_index(raw: Any) -> int | None:
    """Coerce 1-based slot index from int or 'S<k>'/'<k>' string while rejecting bools."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        cleaned = raw.strip().upper()
        if cleaned.startswith("S"):
            cleaned = cleaned[1:]
        if cleaned.isdigit():
            val = int(cleaned)
            return val if val > 0 else None
    return None


def _normalize_extraction_payload(payload: Any) -> dict[str, Any]:
    """Normalize minor LLM JSON quirks (null arrays, date-only valid_from, uppercase enum)."""
    if not isinstance(payload, dict):
        raise ValueError("LLM extraction response must be a JSON object")

    normalized: dict[str, Any] = {
        "add": payload.get("add") or [],
        "invalidate_indices": _coerce_int_indices(payload.get("invalidate_indices")),
        "profile_static": [
            str(x).strip()
            for x in (payload.get("profile_static") or [])
            if isinstance(x, str) and x.strip()
        ]
        if isinstance(payload.get("profile_static"), list)
        else [],
        "profile_dynamic": [
            str(x).strip()
            for x in (payload.get("profile_dynamic") or [])
            if isinstance(x, str) and x.strip()
        ]
        if isinstance(payload.get("profile_dynamic"), list)
        else [],
    }
    if not isinstance(normalized["add"], list):
        raise ValueError("LLM extraction field 'add' must be a JSON array")

    cleaned_facts: list[dict[str, Any]] = []
    for raw_fact in normalized["add"]:
        if not isinstance(raw_fact, dict):
            raise ValueError("Each item in 'add' must be a JSON object")
        fact = dict(raw_fact)
        if fact.get("summary_l0") is None:
            fact["summary_l0"] = ""
        raw_ft = fact.get("fact_type")
        if isinstance(raw_ft, str):
            ft_key = raw_ft.strip().lower()
            mapped_ft = _FACT_TYPE_ALIASES.get(ft_key)
            if mapped_ft is None:
                logger.warning(
                    "Unrecognized LLM fact_type=%r; falling back to 'world'",
                    raw_ft,
                )
                fact["fact_type"] = "world"
            else:
                fact["fact_type"] = mapped_ft
        else:
            fact["fact_type"] = "world"
        uri_subpath = fact.get("uri_subpath")
        if uri_subpath is None or (isinstance(uri_subpath, str) and not uri_subpath.strip()):
            fact["uri_subpath"] = "experiences"
        raw_conf = fact.get("confidence")
        if raw_conf is None or isinstance(raw_conf, bool):
            fact["confidence"] = 0.85
        else:
            try:
                fact["confidence"] = max(0.0, min(1.0, float(raw_conf)))
            except (TypeError, ValueError):
                fact["confidence"] = 0.85
        vf = fact.get("valid_from")
        if isinstance(vf, str):
            vf_stripped = vf.strip()
            if not vf_stripped:
                fact["valid_from"] = None
            elif _DATE_ONLY_RE.match(vf_stripped):
                fact["valid_from"] = f"{vf_stripped}T00:00:00Z"
        vt = fact.get("valid_to")
        if isinstance(vt, str):
            vt_stripped = vt.strip()
            if not vt_stripped:
                fact["valid_to"] = None
            elif _DATE_ONLY_RE.match(vt_stripped):
                fact["valid_to"] = f"{vt_stripped}T23:59:59Z"
        elif vt is not None and not isinstance(vt, datetime):
            fact["valid_to"] = None
        raw_role = fact.get("speaker_role")
        if isinstance(raw_role, str) and raw_role.strip().lower() in {
            "user",
            "assistant",
            "system",
        }:
            fact["speaker_role"] = raw_role.strip().lower()
        else:
            fact["speaker_role"] = None
        fact["supersedes_indices"] = _coerce_int_indices(fact.get("supersedes_indices"))
        fact["entities"] = _coerce_entities(fact.get("entities"), max_entities=8)
        fact["causal_parent_indices"] = _coerce_strict_int_indices(
            fact.get("causal_parent_indices")
        )
        raw_rel_links = fact.get("relation_links")
        cleaned_links: list[dict[str, Any]] = []
        if isinstance(raw_rel_links, list):
            for rl in raw_rel_links:
                if not isinstance(rl, dict):
                    continue
                t_idx = rl.get("target_index")
                if not isinstance(t_idx, int) or isinstance(t_idx, bool) or t_idx <= 0:
                    continue
                lt = rl.get("link_type")
                lt_norm = lt.strip().lower() if isinstance(lt, str) else "extends"
                if lt_norm not in {"causal", "extends", "derives", "supersedes"}:
                    continue
                rl_conf_raw = rl.get("confidence", 0.85)
                try:
                    rl_conf = (
                        max(0.0, min(1.0, float(rl_conf_raw)))
                        if not isinstance(rl_conf_raw, bool)
                        else 0.85
                    )
                except (TypeError, ValueError):
                    rl_conf = 0.85
                cleaned_links.append(
                    {"target_index": t_idx, "link_type": lt_norm, "confidence": rl_conf}
                )
        fact["relation_links"] = cleaned_links
        raw_etypes = fact.get("entity_types")
        fact["entity_types"] = (
            {
                str(k).strip(): str(v).strip().lower()
                for k, v in raw_etypes.items()
                if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
            }
            if isinstance(raw_etypes, dict)
            else {}
        )
        raw_ealiases = fact.get("entity_aliases")
        cleaned_aliases: dict[str, list[str]] = {}
        if isinstance(raw_ealiases, dict):
            for k, vals in raw_ealiases.items():
                if not isinstance(k, str) or not k.strip() or not isinstance(vals, list):
                    continue
                items = [v.strip() for v in vals if isinstance(v, str) and v.strip()]
                if items:
                    cleaned_aliases[k.strip()] = items[:8]
        fact["entity_aliases"] = cleaned_aliases
        cleaned_facts.append(fact)

    normalized["add"] = cleaned_facts

    cleaned_proposals: list[dict[str, Any]] = []
    raw_proposals = payload.get("slot_proposals")
    if isinstance(raw_proposals, list):
        for raw_prop in raw_proposals:
            if not isinstance(raw_prop, dict) or "proposed_value" not in raw_prop:
                continue
            slot_idx = _coerce_slot_index(raw_prop.get("slot_index"))
            if slot_idx is None:
                continue
            raw_conf = raw_prop.get("confidence")
            if raw_conf is None or isinstance(raw_conf, bool):
                conf = 0.8
            else:
                try:
                    conf = max(0.0, min(1.0, float(raw_conf)))
                except (TypeError, ValueError):
                    conf = 0.8
            raw_reason = raw_prop.get("reason")
            reason = raw_reason.strip() if isinstance(raw_reason, str) else ""
            cleaned_proposals.append(
                {
                    "slot_index": slot_idx,
                    "proposed_value": raw_prop["proposed_value"],
                    "reason": reason,
                    "confidence": conf,
                }
            )
    normalized["slot_proposals"] = cleaned_proposals
    return normalized


def _emit_router_usage(body: Any, *, default_model: str) -> None:
    """Non-invasively emit real upstream usage into active capture_model_usage() context."""
    parsed_usage = extract_openai_usage(body)
    if parsed_usage is None:
        return
    prompt_tokens, completion_tokens, total_tokens = parsed_usage
    raw_model = body.get("model") if isinstance(body, dict) else None
    model = (
        raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else default_model
    )
    emit_captured_usage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        model=model,
        estimated=False,
    )


class ModelRouter:
    """Unified fail-fast OpenAI-compatible client for cloud small LLM & commercial Embedding."""

    def __init__(
        self,
        cfg: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cfg = cfg
        self._transport = transport

    @property
    def model_name(self) -> str:
        """Configured LLM model identifier."""
        return self.cfg.llm_model

    def resolve_decision_model_config(self) -> tuple[str, str, str, float]:
        """Resolve optional Decision Model endpoint/key/model/timeout with fail-fast check.

        When all MEMOHUB_DECISION_MODEL_* fields are empty, seamlessly reuses MEMOHUB_LLM_*.
        When base_url or model name is explicitly set without api_key, raises ConfigurationError.
        """
        dec_url = self.cfg.decision_model_base_url.strip()
        dec_key = self.cfg.decision_model_api_key.strip()
        dec_model = self.cfg.decision_model_name.strip()
        timeout_s = float(self.cfg.decision_model_timeout_s)

        if not dec_url and not dec_key and not dec_model:
            llm_key = self.cfg.llm_api_key.strip()
            if not llm_key:
                raise ConfigurationError(
                    "MEMOHUB_LLM_API_KEY is required when falling back from Decision Model."
                )
            return self.cfg.llm_base_url, llm_key, self.cfg.llm_model, timeout_s

        if not dec_key:
            raise ConfigurationError(
                "MEMOHUB_DECISION_MODEL_API_KEY is required when "
                "MEMOHUB_DECISION_MODEL_BASE_URL or MEMOHUB_DECISION_MODEL_NAME is set."
            )
        return (
            dec_url or self.cfg.llm_base_url,
            dec_key,
            dec_model or self.cfg.llm_model,
            timeout_s,
        )

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Generate embedding vectors via OpenAI-compatible /embeddings endpoint."""
        api_key = self.cfg.embedding_api_key.strip()
        if not api_key:
            raise ConfigurationError(
                "MEMOHUB_EMBEDDING_API_KEY is required; vector-less fallback is disabled."
            )
        if not texts:
            return []

        url = f"{self.cfg.embedding_base_url.rstrip('/')}/embeddings"
        async with _create_async_client(
            url, timeout=self.cfg.embedding_timeout_s, transport=self._transport
        ) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                json={"model": self.cfg.embedding_model, "input": texts},
            )
            resp.raise_for_status()
            body = resp.json()

        raw_rows = body.get("data")
        if not isinstance(raw_rows, list):
            raise ValueError("Invalid /embeddings response: missing 'data' list")

        ordered_rows = [
            row
            for _, row in sorted(
                enumerate(raw_rows),
                key=lambda pair: (
                    pair[1]["index"]
                    if isinstance(pair[1], dict)
                    and isinstance(pair[1].get("index"), int)
                    and not isinstance(pair[1].get("index"), bool)
                    else pair[0]
                ),
            )
        ]
        if len(ordered_rows) != len(texts):
            raise ValueError(
                f"Embedding count mismatch: expected {len(texts)}, got {len(ordered_rows)}"
            )

        vectors: list[list[float]] = []
        for row in ordered_rows:
            if not isinstance(row, dict) or not isinstance(row.get("embedding"), list):
                raise ValueError("Invalid /embeddings response: row missing 'embedding' list")
            try:
                vec = [float(v) for v in row["embedding"]]
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "Invalid /embeddings response: 'embedding' must contain numbers"
                ) from exc
            if len(vec) != self.cfg.embedding_dim:
                raise EmbeddingDimensionError(
                    f"Expected embedding dimension {self.cfg.embedding_dim}, got {len(vec)}"
                )
            vectors.append(vec)
        _emit_router_usage(body, default_model=self.cfg.embedding_model)
        return vectors

    async def extract_facts_and_profile(
        self,
        conversation_text: str,
        existing_indexed_facts: list[tuple[int, str]],
        reference_time: datetime | None = None,
        existing_slots: list[tuple[int, str, Any, str]] | None = None,
        *,
        extraction_guide: str | None = None,
        supporting_context: str | None = None,
        ontology: dict[str, Any] | None = None,
    ) -> ExtractionResult:
        """Extract atomic facts, conflict indices (1..N), slot proposals (S1..SK), and profile."""
        api_key = self.cfg.llm_api_key.strip()
        if not api_key:
            raise ConfigurationError("MEMOHUB_LLM_API_KEY is required for memory extraction.")
        if not conversation_text.strip():
            return ExtractionResult()

        ref_dt = reference_time or utc_now()
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=UTC)
        else:
            ref_dt = ref_dt.astimezone(UTC)

        if existing_indexed_facts:
            formatted_existing = "\n".join(
                f"[{idx}] {fact_text}" for idx, fact_text in existing_indexed_facts
            )
        else:
            formatted_existing = "(none)"

        slot_section = ""
        if existing_slots:
            formatted_slots = "\n".join(
                f"[S{idx}] {slot_key} = {json.dumps(val, ensure_ascii=False)} ({vtype})"
                for idx, slot_key, val, vtype in existing_slots
            )
            slot_section = f"\n\nexisting_active_slots:\n{formatted_slots}"

        guide_section = ""
        if extraction_guide and extraction_guide.strip():
            guide_section = f"\n\nspace_extraction_guide:\n{extraction_guide.strip()}"

        ontology_section = ""
        if isinstance(ontology, dict) and (
            ontology.get("entity_types") or ontology.get("relation_types")
        ):
            ontology_section = (
                "\n\nspace_ontology_whitelist:\n"
                f"{json.dumps(ontology, ensure_ascii=False)}"
            )

        context_section = ""
        if supporting_context and supporting_context.strip():
            context_section = f"\n\nsupporting_context:\n{supporting_context.strip()}"

        user_prompt = (
            f"reference_time_utc: {ref_dt.isoformat()}\n\n"
            f"existing_active_facts:\n{formatted_existing}"
            f"{slot_section}"
            f"{guide_section}"
            f"{ontology_section}"
            f"{context_section}\n\n"
            f"conversation:\n{conversation_text}"
        )

        url = f"{self.cfg.llm_base_url.rstrip('/')}/chat/completions"
        payload: dict[str, Any] = {
            "model": self.cfg.llm_model,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _EXTRACTION_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
        reasoning_effort = self.cfg.llm_reasoning_effort.strip()
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        async with _create_async_client(
            url, timeout=self.cfg.llm_timeout_s, transport=self._transport
        ) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
            )
            resp.raise_for_status()
            body = resp.json()

        parsed = _parse_chat_json_content(body)
        normalized = _normalize_extraction_payload(parsed)
        result = ExtractionResult.model_validate(normalized)
        _emit_router_usage(body, default_model=self.cfg.llm_model)
        return result

    async def consolidate(
        self,
        facts: list[tuple[int, str]],
        existing_observations: list[str] | None = None,
        *,
        track: str = "observation",
    ) -> ConsolidationResult:
        """Synthesize same-bucket L1 facts `[1]..[N]` into L2_observation candidates."""
        api_key = self.cfg.llm_api_key.strip()
        if not api_key:
            raise ConfigurationError("MEMOHUB_LLM_API_KEY is required for memory consolidation.")
        if not facts:
            return ConsolidationResult()

        formatted_facts = "\n".join(f"[{idx}] {fact_text}" for idx, fact_text in facts)
        cleaned_existing = [
            obs.strip()
            for obs in (existing_observations or [])
            if isinstance(obs, str) and obs.strip()
        ]
        existing_block = (
            "\n".join(f"[O{idx}] {obs}" for idx, obs in enumerate(cleaned_existing, start=1))
            if cleaned_existing
            else "(none)"
        )
        track_line = f"evolution_track: {track}\n\n" if track != "observation" else ""
        user_prompt = (
            f"{track_line}"
            f"same_bucket_active_facts:\n{formatted_facts}\n\n"
            f"existing_observations:\n{existing_block}"
        )

        url = f"{self.cfg.llm_base_url.rstrip('/')}/chat/completions"
        payload: dict[str, Any] = {
            "model": self.cfg.llm_model,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _CONSOLIDATION_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
        reasoning_effort = self.cfg.llm_reasoning_effort.strip()
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort

        async with _create_async_client(
            url, timeout=self.cfg.llm_timeout_s, transport=self._transport
        ) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
            )
            resp.raise_for_status()
            body = resp.json()

        parsed = _parse_chat_json_content(body)
        normalized = _normalize_consolidation_payload(parsed)
        result = ConsolidationResult.model_validate(normalized)
        _emit_router_usage(body, default_model=self.cfg.llm_model)
        return result

    async def reflect(
        self,
        query: str,
        evidence: list[tuple[int, str]],
    ) -> ReflectSynthesisResult:
        """Synthesize a grounded answer from `[1]..[M]` integer-numbered authorized evidence."""
        api_key = self.cfg.llm_api_key.strip()
        if not api_key:
            raise ConfigurationError("MEMOHUB_LLM_API_KEY is required for Reflect Q&A.")
        cleaned_query = query.strip()
        if not cleaned_query or not evidence:
            return ReflectSynthesisResult(
                answer="No authorized memory evidence found for this query.",
                cited_indices=[],
                confidence=0.0,
            )

        formatted_evidence = "\n".join(f"[{idx}] {text}" for idx, text in evidence)
        user_prompt = (
            f"question:\n{cleaned_query}\n\n"
            f"authorized_evidence:\n{formatted_evidence}"
        )

        url = f"{self.cfg.llm_base_url.rstrip('/')}/chat/completions"
        payload: dict[str, Any] = {
            "model": self.cfg.llm_model,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _REFLECT_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
        reasoning_effort = self.cfg.llm_reasoning_effort.strip()
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort

        async with _create_async_client(
            url, timeout=self.cfg.llm_timeout_s, transport=self._transport
        ) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
            )
            resp.raise_for_status()
            body = resp.json()

        parsed = _parse_chat_json_content(body)
        normalized = _normalize_reflect_payload(parsed)
        result = ReflectSynthesisResult.model_validate(normalized)
        _emit_router_usage(body, default_model=self.cfg.llm_model)
        return result

    async def score_compaction_candidates(
        self,
        *,
        goal: str,
        next_action: str,
        candidates: list[tuple[int, str]],
    ) -> dict[int, float]:
        """Score `[1]..[N]` compaction candidate turns (0.0..1.0) using Decision Model config."""
        if not candidates:
            return {}
        base_url, api_key, model_name, timeout_s = self.resolve_decision_model_config()
        formatted = "\n".join(f"[{idx}] {text}" for idx, text in candidates)
        user_prompt = (
            f"goal: {goal or '(none)'}\n"
            f"next_action: {next_action or '(none)'}\n\n"
            f"candidates:\n{formatted}"
        )
        url = f"{base_url.rstrip('/')}/chat/completions"
        payload: dict[str, Any] = {
            "model": model_name,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You score older conversation turns for goal-aware context compaction. "
                        "Return strict JSON: {\"scores\": {\"1\": 0.85, \"2\": 0.10}} where keys "
                        "are integer candidate indices and values are relevance floats in [0, 1]."
                    ),
                },
                {"role": "user", "content": user_prompt},
            ],
        }
        async with _create_async_client(
            url, timeout=timeout_s, transport=self._transport
        ) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
            )
            resp.raise_for_status()
            body = resp.json()

        parsed = _parse_chat_json_content(body)
        raw_scores = parsed.get("scores", parsed) if isinstance(parsed, dict) else {}
        valid_indices = {idx for idx, _ in candidates}
        out: dict[int, float] = {}
        if isinstance(raw_scores, dict):
            for k, v in raw_scores.items():
                try:
                    idx_int = int(k)
                    val_f = float(v)
                except (TypeError, ValueError):
                    continue
                if idx_int in valid_indices and not isinstance(v, bool):
                    out[idx_int] = max(0.0, min(1.0, val_f))
        _emit_router_usage(body, default_model=model_name)
        return out

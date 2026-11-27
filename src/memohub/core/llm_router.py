"""OpenAI-compatible router for required Cloud Small LLM & Commercial Embedding."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from memohub.config import Settings
from memohub.exceptions import ConfigurationError, EmbeddingDimensionError
from memohub.models import ExtractionResult, utc_now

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
  - "confidence": float between 0.0 and 1.0
  - "supersedes_indices": array of 1-based integers from the provided existing facts list
    that this new fact updates or contradicts. NEVER invent indices or IDs not in the list.
- "invalidate_indices": array of 1-based integers from the provided existing facts list
  that are no longer valid.
- "profile_static": array of durable long-term user attributes/preferences inferred or stated.
- "profile_dynamic": array of current short-term goals, projects, or active context.

Language rule: Preserve the original language and exact proper nouns, code tokens, file paths,
and identifiers from the input (output Chinese facts in Chinese and English facts in English;
never translate Chinese input into English or vice versa).

Return ONLY raw valid JSON matching this schema with no commentary."""


def _strip_json_fences(raw: str) -> str:
    """Strip an anchored outer markdown code fence around JSON output."""
    text = raw.strip()
    match = _FENCED_JSON_RE.fullmatch(text)
    if match:
        return match.group(1).strip()
    return text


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
        fact["supersedes_indices"] = _coerce_int_indices(fact.get("supersedes_indices"))
        cleaned_facts.append(fact)

    normalized["add"] = cleaned_facts
    return normalized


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
        return vectors

    async def extract_facts_and_profile(
        self,
        conversation_text: str,
        existing_indexed_facts: list[tuple[int, str]],
        reference_time: datetime | None = None,
    ) -> ExtractionResult:
        """Extract atomic facts, conflict indices (1..N), and dual-layer profile updates."""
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

        user_prompt = (
            f"reference_time_utc: {ref_dt.isoformat()}\n\n"
            f"existing_active_facts:\n{formatted_existing}\n\n"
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

        choices = body.get("choices") or []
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
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            cleaned = _strip_json_fences(text)
            try:
                parsed = json.loads(cleaned)
            except json.JSONDecodeError:
                # Fallback: extract outermost JSON object if extra prose surrounded it
                start = cleaned.find("{")
                end = cleaned.rfind("}")
                if start != -1 and end > start:
                    try:
                        parsed = json.loads(cleaned[start : end + 1])
                    except json.JSONDecodeError as inner_exc:
                        raise ValueError(f"LLM returned invalid JSON: {inner_exc}") from inner_exc
                else:
                    raise ValueError(f"LLM returned invalid JSON: {exc}") from exc

        normalized = _normalize_extraction_payload(parsed)
        return ExtractionResult.model_validate(normalized)

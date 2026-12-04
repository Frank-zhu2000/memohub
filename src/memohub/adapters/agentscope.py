"""Zero-heavy-dependency AgentScope LongTermMemory thin-shell adapter for MemoHub Core REST API."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(int(raw.strip()), minimum)
    except ValueError:
        return default


def _env_float(name: str, default: float, *, minimum: float = 0.05) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(float(raw.strip()), minimum)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in {"0", "false", "no", "off"}:
        return False
    if lowered in {"1", "true", "yes", "on"}:
        return True
    return default


def _is_loopback(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def _default_async_client(base_url: str, timeout_s: float) -> httpx.AsyncClient:
    """Create an AsyncClient bypassing env proxies for loopback or malformed NO_PROXY."""
    if _is_loopback(base_url):
        return httpx.AsyncClient(timeout=timeout_s, trust_env=False)
    try:
        return httpx.AsyncClient(timeout=timeout_s)
    except httpx.InvalidURL:
        return httpx.AsyncClient(timeout=timeout_s, trust_env=False)


def _default_sync_client(base_url: str, timeout_s: float) -> httpx.Client:
    """Create a sync Client bypassing env proxies for loopback or malformed NO_PROXY."""
    if _is_loopback(base_url):
        return httpx.Client(timeout=timeout_s, trust_env=False)
    try:
        return httpx.Client(timeout=timeout_s)
    except httpx.InvalidURL:
        return httpx.Client(timeout=timeout_s, trust_env=False)


def _redact_secret(text: str, api_key: str) -> str:
    if not api_key:
        return text
    stripped = api_key.strip()
    sanitized = text.replace(api_key, "[REDACTED]")
    if stripped:
        sanitized = sanitized.replace(stripped, "[REDACTED]")
    return sanitized


def _quote_segment(value: str) -> str:
    return quote(value, safe="")


def _extract_block_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, (list, tuple)):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, str):
                stripped = item.strip()
                if stripped:
                    parts.append(stripped)
            elif isinstance(item, dict):
                block_type = item.get("type")
                text = item.get("text")
                if block_type in (None, "text", "input_text", "output_text") and isinstance(
                    text, str
                ):
                    stripped = text.strip()
                    if stripped:
                        parts.append(stripped)
                elif "content" in item:
                    nested = _extract_block_text(item.get("content"))
                    if nested:
                        parts.append(nested)
            else:
                nested = _extract_object_text(item)
                if nested:
                    parts.append(nested)
        return "\n".join(parts)
    if isinstance(raw, dict):
        if isinstance(raw.get("text"), str):
            return raw["text"].strip()
        if "content" in raw:
            return _extract_block_text(raw.get("content"))
        return ""
    return _extract_object_text(raw)


def _extract_object_text(obj: Any) -> str:
    content = getattr(obj, "content", None)
    if content is not None:
        return _extract_block_text(content)
    getter = getattr(obj, "get_text_content", None)
    if callable(getter):
        text = getter()
        if isinstance(text, str):
            return text.strip()
    return ""


def _extract_message_lines(msgs: Any) -> list[str]:
    if msgs is None:
        return []
    if isinstance(msgs, str):
        stripped = msgs.strip()
        return [stripped] if stripped else []
    if isinstance(msgs, dict):
        # Text content block without role/name/content
        if (
            msgs.get("type") in {"text", "input_text", "output_text"}
            and isinstance(msgs.get("text"), str)
            and "role" not in msgs
            and "name" not in msgs
            and "content" not in msgs
        ):
            stripped = msgs["text"].strip()
            return [stripped] if stripped else []
        role = msgs.get("role") or msgs.get("name")
        raw_content = msgs.get("content", msgs.get("text"))
        text = _extract_block_text(raw_content)
        if not text:
            return []
        role_str = str(role).strip() if role is not None else ""
        return [f"{role_str}: {text}" if role_str else text]
    if isinstance(msgs, (list, tuple)):
        lines: list[str] = []
        for item in msgs:
            lines.extend(_extract_message_lines(item))
        return lines

    # Duck-typed AgentScope Msg object (has .content / .role / .name)
    text = _extract_object_text(msgs)
    if not text:
        return []
    role = getattr(msgs, "role", None) or getattr(msgs, "name", None)
    role_str = str(role).strip() if role is not None else ""
    return [f"{role_str}: {text}" if role_str else text]


def _extract_query_text(msg: Any) -> str:
    if msg is None:
        return ""
    if isinstance(msg, str):
        return msg.strip()
    if isinstance(msg, (list, tuple)):
        parts = [_extract_query_text(item) for item in msg]
        return " ".join(p for p in parts if p)
    if isinstance(msg, dict):
        if isinstance(msg.get("text"), str) and "content" not in msg:
            return msg["text"].strip()
        return _extract_block_text(msg.get("content", msg.get("text")))
    return _extract_object_text(msg)


def _bound_recent_turns(turns: list[str], max_chars: int) -> str:
    if not turns or max_chars <= 0:
        return ""
    selected: list[str] = []
    total_len = 0
    for turn in reversed(turns):
        sep = 1 if selected else 0
        if total_len + sep + len(turn) <= max_chars:
            selected.append(turn)
            total_len += sep + len(turn)
        else:
            if not selected:
                selected.append(turn[:max_chars])
            break
    selected.reverse()
    return "\n".join(selected)


def _format_profile_and_recall(
    data: dict[str, Any],
    *,
    include_profile: bool,
) -> str:
    blocks: list[str] = []

    if include_profile:
        profile = data.get("profile")
        if isinstance(profile, dict):
            static_raw = profile.get("static_facts")
            dynamic_raw = profile.get("dynamic_context")
            static_facts = (
                [str(x).strip() for x in static_raw if x is not None and str(x).strip()]
                if isinstance(static_raw, list)
                else []
            )
            dynamic_ctx = (
                [str(x).strip() for x in dynamic_raw if x is not None and str(x).strip()]
                if isinstance(dynamic_raw, list)
                else []
            )
            if static_facts or dynamic_ctx:
                lines = ["<memohub_profile>"]
                if static_facts:
                    lines.append("Static: " + "; ".join(static_facts))
                if dynamic_ctx:
                    lines.append("Dynamic: " + "; ".join(dynamic_ctx))
                lines.append("</memohub_profile>")
                blocks.append("\n".join(lines))

    items = data.get("items")
    if isinstance(items, list) and items:
        bullets: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_uri = item.get("uri_path")
            raw_text = item.get("text")
            uri = str(raw_uri) if raw_uri is not None else ""
            text = str(raw_text).strip() if raw_text is not None else ""
            if text:
                bullets.append(f"- [{uri}] {text}")
        if bullets:
            blocks.append("<memohub_recall>\n" + "\n".join(bullets) + "\n</memohub_recall>")

    return "\n\n".join(blocks)


@dataclass(slots=True)
class AgentScopeMemoryConfig:
    """Configuration for the zero-heavy-dependency MemoHub AgentScope adapter."""

    base_url: str = "http://127.0.0.1:8765"
    api_key: str = ""
    tenant_id: str = "local"
    space_id: str = "personal:owner"
    user_id: str = "owner"
    agent_id: str = "agentscope"
    timeout_s: float = 3.0
    recall_budget_tokens: int = 1024
    recall_top_k: int = 5
    max_chars: int = 4000
    fail_open: bool = True

    @classmethod
    def from_env(cls) -> AgentScopeMemoryConfig:
        base_url = (os.getenv("MEMOHUB_URL") or "http://127.0.0.1:8765").strip().rstrip("/")
        return cls(
            base_url=base_url or "http://127.0.0.1:8765",
            api_key=os.getenv("MEMOHUB_API_KEY", "").strip(),
            tenant_id=(os.getenv("MEMOHUB_TENANT_ID") or "local").strip() or "local",
            space_id=(os.getenv("MEMOHUB_SPACE_ID") or "personal:owner").strip()
            or "personal:owner",
            user_id=(os.getenv("MEMOHUB_USER_ID") or "owner").strip() or "owner",
            agent_id=(os.getenv("MEMOHUB_AGENT_ID") or "agentscope").strip() or "agentscope",
            timeout_s=_env_float("MEMOHUB_ADAPTER_TIMEOUT_S", 3.0, minimum=0.05),
            recall_budget_tokens=_env_int("MEMOHUB_HOOK_RECALL_BUDGET_TOKENS", 1024, minimum=1),
            recall_top_k=_env_int("MEMOHUB_ADAPTER_TOP_K", 5, minimum=1),
            max_chars=_env_int("MEMOHUB_HOOK_STOP_MAX_CHARS", 4000, minimum=1),
            fail_open=_env_bool("MEMOHUB_ADAPTER_FAIL_OPEN", True),
        )


class MemoHubAgentScopeMemory:
    """AgentScope LongTermMemory-compatible thin HTTP adapter for MemoHub Core API."""

    def __init__(
        self,
        config: AgentScopeMemoryConfig | None = None,
        *,
        async_client_factory: Callable[[float], httpx.AsyncClient] | None = None,
        sync_client_factory: Callable[[float], httpx.Client] | None = None,
    ) -> None:
        self.config = config or AgentScopeMemoryConfig.from_env()
        self._base_url = self.config.base_url.strip().rstrip("/")
        self._async_client_factory = async_client_factory
        self._sync_client_factory = sync_client_factory

    def _build_async_client(self) -> httpx.AsyncClient:
        if self._async_client_factory is not None:
            return self._async_client_factory(self.config.timeout_s)
        return _default_async_client(self._base_url, self.config.timeout_s)

    def _build_sync_client(self) -> httpx.Client:
        if self._sync_client_factory is not None:
            return self._sync_client_factory(self.config.timeout_s)
        return _default_sync_client(self._base_url, self.config.timeout_s)

    def _validate_base_url(self) -> None:
        parsed = urlsplit(self._base_url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"Unsupported MemoHub base_url: {self._base_url!r}")

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "X-Tenant-Id": self.config.tenant_id,
            "X-User-Id": self.config.user_id,
            "X-Agent-Id": self.config.agent_id,
        }
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        return headers

    def _build_retain_payload(
        self,
        lines: list[str],
        *,
        visibility: str,
        metadata: dict[str, Any] | None,
        thinking: str | None = "",
    ) -> dict[str, Any] | None:
        clean_thinking = thinking.strip() if isinstance(thinking, str) else ""
        effective_lines = list(lines)
        if not effective_lines and clean_thinking:
            effective_lines = [clean_thinking]
        content = _bound_recent_turns(effective_lines, self.config.max_chars)
        if not content:
            return None

        merged_metadata: dict[str, Any] = dict(metadata or {})
        merged_metadata["harness"] = "agentscope"
        if clean_thinking and lines:
            merged_metadata["thinking"] = clean_thinking[:500]
        return {
            "content": content,
            "kind": "conversation",
            "subject_id": self.config.user_id,
            "visibility": visibility,
            "metadata": merged_metadata,
        }

    def _build_recall_payload(
        self,
        query: str,
        *,
        limit: int | None,
        include_profile: bool,
        as_of: str | None,
    ) -> dict[str, Any]:
        top_k = limit if (limit is not None and limit > 0) else self.config.recall_top_k
        payload: dict[str, Any] = {
            "query": query,
            "subject_id": self.config.user_id,
            "budget_tokens": self.config.recall_budget_tokens,
            "top_k": top_k,
            "include_profile": include_profile,
        }
        if as_of is not None:
            payload["as_of"] = as_of
        return payload

    async def _request_async(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._validate_base_url()
        url = f"{self._base_url}{path}"
        headers = self._headers()
        if payload is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        async with self._build_async_client() as client:
            resp = await client.request(method, url, json=payload, headers=headers)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        raw = resp.text.strip()
        if not raw:
            return {}
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Expected JSON object response from MemoHub Core API")
        return data

    def _request_sync(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._validate_base_url()
        url = f"{self._base_url}{path}"
        headers = self._headers()
        if payload is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        with self._build_sync_client() as client:
            resp = client.request(method, url, json=payload, headers=headers)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        raw = resp.text.strip()
        if not raw:
            return {}
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Expected JSON object response from MemoHub Core API")
        return data

    def _handle_error(self, op: str, exc: Exception) -> str:
        redacted = _redact_secret(f"{type(exc).__name__}: {exc}", self.config.api_key)
        if not self.config.fail_open:
            raise RuntimeError(f"MemoHub {op} failed: {redacted}") from None
        return redacted

    async def record_to_memory(
        self,
        thinking: str | None = "",
        content: Any = None,
        *,
        visibility: str = "private",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Submit bounded agent memory notes to POST /v1/spaces/{space_id}/retain."""
        try:
            payload = self._build_retain_payload(
                _extract_message_lines(content),
                visibility=visibility,
                metadata=metadata,
                thinking=thinking,
            )
            if payload is None:
                return {"retained": False}
            path = f"/v1/spaces/{_quote_segment(self.config.space_id)}/retain"
            data = await self._request_async("POST", path, payload)
            return {**data, "retained": True}
        except Exception as exc:
            err = self._handle_error("retain", exc)
            return {"retained": False, "error": err}

    async def retrieve_from_memory(
        self,
        keywords: str | list[str],
        limit: int | None = None,
        *,
        include_profile: bool = True,
        as_of: str | None = None,
    ) -> list[dict[str, Any]]:
        """Query POST /v1/spaces/{space_id}/recall and return recalled memory items."""
        try:
            query = _extract_query_text(keywords)
            if not query:
                return []
            path = f"/v1/spaces/{_quote_segment(self.config.space_id)}/recall"
            payload = self._build_recall_payload(
                query,
                limit=limit,
                include_profile=include_profile,
                as_of=as_of,
            )
            data = await self._request_async("POST", path, payload)
            items = data.get("items")
            if not isinstance(items, list):
                return []
            return [item for item in items if isinstance(item, dict)]
        except Exception as exc:
            self._handle_error("recall", exc)
            return []

    async def record(
        self,
        msgs: Any,
        *,
        visibility: str = "private",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """AgentScope LongTermMemoryBase.record adapter forwarding to POST /retain."""
        return await self.record_to_memory(
            content=msgs,
            visibility=visibility,
            metadata=metadata,
        )

    async def retrieve(
        self,
        msg: Any,
        limit: int | None = None,
        *,
        include_profile: bool = True,
        as_of: str | None = None,
    ) -> str:
        """AgentScope LongTermMemoryBase.retrieve adapter returning formatted context string."""
        try:
            query = _extract_query_text(msg)
            if not query:
                return ""
            path = f"/v1/spaces/{_quote_segment(self.config.space_id)}/recall"
            payload = self._build_recall_payload(
                query,
                limit=limit,
                include_profile=include_profile,
                as_of=as_of,
            )
            data = await self._request_async("POST", path, payload)
            return _format_profile_and_recall(data, include_profile=include_profile)
        except Exception as exc:
            self._handle_error("recall", exc)
            return ""

    async def get_profile(self, subject_id: str | None = None) -> dict[str, Any]:
        """Fetch user dual-layer profile from GET /v1/spaces/{space_id}/profile/{subject_id}."""
        try:
            raw_subject = subject_id if isinstance(subject_id, str) else ""
            target_subject = raw_subject.strip() or self.config.user_id
            path = (
                f"/v1/spaces/{_quote_segment(self.config.space_id)}"
                f"/profile/{_quote_segment(target_subject)}"
            )
            return await self._request_async("GET", path)
        except Exception as exc:
            self._handle_error("profile", exc)
            return {}

    def record_sync(
        self,
        msgs: Any,
        *,
        visibility: str = "private",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Synchronous retain wrapper using httpx.Client (safe inside or outside event loops)."""
        try:
            payload = self._build_retain_payload(
                _extract_message_lines(msgs),
                visibility=visibility,
                metadata=metadata,
            )
            if payload is None:
                return {"retained": False}
            path = f"/v1/spaces/{_quote_segment(self.config.space_id)}/retain"
            data = self._request_sync("POST", path, payload)
            return {**data, "retained": True}
        except Exception as exc:
            err = self._handle_error("retain", exc)
            return {"retained": False, "error": err}

    def retrieve_sync(
        self,
        msg: Any,
        limit: int | None = None,
        *,
        include_profile: bool = True,
        as_of: str | None = None,
    ) -> str:
        """Synchronous retrieve wrapper using httpx.Client (safe inside or outside event loops)."""
        try:
            query = _extract_query_text(msg)
            if not query:
                return ""
            path = f"/v1/spaces/{_quote_segment(self.config.space_id)}/recall"
            payload = self._build_recall_payload(
                query,
                limit=limit,
                include_profile=include_profile,
                as_of=as_of,
            )
            data = self._request_sync("POST", path, payload)
            return _format_profile_and_recall(data, include_profile=include_profile)
        except Exception as exc:
            self._handle_error("recall", exc)
            return ""

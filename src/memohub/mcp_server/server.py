"""Thin MCP Server shell on mcp 2.x forwarding tool calls to MemoHub Core REST API."""

from __future__ import annotations

import argparse
import contextvars
import hmac
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.applications import Starlette


class MemoHubToolError(ToolError, RuntimeError):
    """Actionable tool error preserved by mcp 2.x while remaining a RuntimeError."""


def _normalize_http_path(raw_path: str) -> str:
    path = raw_path.strip() if raw_path else "/mcp"
    if not path:
        return "/mcp"
    return path if path.startswith("/") else f"/{path}"


@dataclass(slots=True)
class McpServerConfig:
    """Runtime configuration for the MemoHub thin MCP server shell."""

    base_url: str = "http://127.0.0.1:8765"
    api_key: str = ""
    tenant_id: str = "local"
    default_space: str = "personal:owner"
    default_user: str = "owner"
    agent_id: str = "mcp-client"
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 8766
    path: str = "/mcp"
    timeout_s: float = 8.0

    def __post_init__(self) -> None:
        self.base_url = self.base_url.rstrip("/")
        self.path = _normalize_http_path(self.path)

    @classmethod
    def from_env(cls) -> McpServerConfig:
        raw_port = (os.getenv("MEMOHUB_MCP_PORT") or "").strip()
        raw_timeout = (os.getenv("MEMOHUB_MCP_TIMEOUT_S") or "").strip()
        return cls(
            base_url=(os.getenv("MEMOHUB_URL") or "http://127.0.0.1:8765").rstrip("/"),
            api_key=os.getenv("MEMOHUB_API_KEY", ""),
            tenant_id=os.getenv("MEMOHUB_TENANT_ID") or "local",
            default_space=os.getenv("MEMOHUB_SPACE_ID") or "personal:owner",
            default_user=os.getenv("MEMOHUB_USER_ID") or "owner",
            agent_id=os.getenv("MEMOHUB_AGENT_ID") or "mcp-client",
            transport=os.getenv("MEMOHUB_MCP_TRANSPORT") or "stdio",
            host=os.getenv("MEMOHUB_MCP_HOST") or "127.0.0.1",
            port=int(raw_port) if raw_port else 8766,
            path=os.getenv("MEMOHUB_MCP_PATH") or "/mcp",
            timeout_s=float(raw_timeout) if raw_timeout else 8.0,
        )


_REQUEST_SPACE_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "memohub_mcp_request_space", default=None
)
_REQUEST_AUTH_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "memohub_mcp_request_auth", default=None
)


def _resolve_space(space_id: str | None, config: McpServerConfig) -> str:
    return space_id or _REQUEST_SPACE_OVERRIDE.get() or config.default_space


def _encode_segment(val: str) -> str:
    return quote(val, safe="")


def _validate_path_id(val: str, *, field_name: str) -> str:
    """Reject path traversal, slashes, query/fragment delimiters, or control chars in IDs."""
    cleaned = val.strip()
    if (
        not cleaned
        or len(cleaned) > 256
        or cleaned in {".", ".."}
        or any(
            ch in {"/", "\\", "?", "#"} or ch.isspace() or ord(ch) < 32 or ord(ch) == 127
            for ch in cleaned
        )
    ):
        raise MemoHubToolError(
            f"Invalid {field_name}: must be a single path-safe identifier without slashes or '..'."
        )
    return cleaned


def _build_headers(config: McpServerConfig) -> dict[str, str]:
    headers = {
        "X-Tenant-Id": config.tenant_id,
        "X-User-Id": config.default_user,
        "X-Agent-Id": config.agent_id,
    }
    override_auth = _REQUEST_AUTH_OVERRIDE.get()
    if override_auth:
        headers["Authorization"] = override_auth
    elif config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    return headers


def _redact_secret(text: str, secret: str) -> str:
    out = text
    if secret:
        out = out.replace(secret, "[REDACTED]")
    override_auth = _REQUEST_AUTH_OVERRIDE.get()
    if override_auth:
        raw_tok = (
            override_auth[len("Bearer ") :]
            if override_auth.startswith("Bearer ")
            else override_auth
        )
        if raw_tok:
            out = out.replace(raw_tok, "[REDACTED]")
    return out


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _default_async_client(base_url: str, timeout_s: float) -> httpx.AsyncClient:
    """Create an AsyncClient bypassing env proxies for loopback or malformed NO_PROXY."""
    host = (urlsplit(base_url).hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        return httpx.AsyncClient(timeout=timeout_s, trust_env=False)
    try:
        return httpx.AsyncClient(timeout=timeout_s)
    except httpx.InvalidURL:
        return httpx.AsyncClient(timeout=timeout_s, trust_env=False)


async def _request_json(
    client_factory: Callable[[float], httpx.AsyncClient] | None,
    config: McpServerConfig,
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    effective_timeout = config.timeout_s if timeout_s is None else timeout_s
    factory = client_factory or (lambda t: _default_async_client(config.base_url, t))
    url = f"{config.base_url}{path}"

    try:
        async with factory(effective_timeout) as client:
            resp = await client.request(
                method,
                url,
                headers=_build_headers(config),
                json=json_body,
                params=params,
            )
    except httpx.HTTPError as exc:
        raise MemoHubToolError(
            _redact_secret(
                f"MemoHub API transport error ({type(exc).__name__}) while calling {path}",
                config.api_key,
            )
        ) from exc

    if resp.is_error:
        detail: Any = resp.text[:300]
        matched_rules: Any = None
        expected_version: Any = None
        actual_version: Any = None
        try:
            err_body = resp.json()
            if isinstance(err_body, dict):
                detail = err_body.get("detail", detail)
                matched_rules = err_body.get("matched_rules")
                expected_version = err_body.get("expected_version")
                actual_version = err_body.get("actual_version")
        except ValueError:
            pass
        message = f"MemoHub API error {resp.status_code}: {detail}"
        if matched_rules is not None:
            message = f"{message} (matched_rules={matched_rules})"
        if expected_version is not None or actual_version is not None:
            message = (
                f"{message} (expected_version={expected_version}, actual_version={actual_version})"
            )
        raise MemoHubToolError(_redact_secret(message, config.api_key))

    try:
        payload = resp.json()
    except ValueError as exc:
        raise MemoHubToolError(
            _redact_secret(
                f"MemoHub API returned invalid JSON ({resp.status_code}) while calling {path}",
                config.api_key,
            )
        ) from exc
    if isinstance(payload, dict):
        return payload
    return {"result": payload}


def create_mcp_server(
    config: McpServerConfig | None = None,
    *,
    client_factory: Callable[[float], httpx.AsyncClient] | None = None,
) -> MCPServer:
    """Create thin MCPServer registering MemoHub's 15 memory, multimodal & governance tools."""
    cfg = config or McpServerConfig.from_env()
    server = MCPServer("memohub")

    @server.tool()
    async def memory_profile(
        space_id: str | None = None,
        subject_id: str | None = None,
    ) -> dict[str, Any]:
        """Fast-path (~50ms) read of static & dynamic user/project profile."""
        target_space = _resolve_space(space_id, cfg)
        target_subject = subject_id or cfg.default_user
        path = (
            f"/v1/spaces/{_encode_segment(target_space)}"
            f"/profile/{_encode_segment(target_subject)}"
        )
        return await _request_json(client_factory, cfg, "GET", path)

    @server.tool()
    async def memory_recall(
        query: str,
        space_id: str | None = None,
        subject_id: str | None = None,
        as_of: str | None = None,
        budget_tokens: int = 2048,
        top_k: int = 10,
        include_profile: bool = True,
        uri_prefix: str | None = None,
        fact_types: list[str] | None = None,
        visibilities: list[str] | None = None,
        min_confidence: float | None = None,
        search_mode: str = "memories",
        tags: list[str] | None = None,
        session_id: str | None = None,
        max_per_source: int | None = None,
    ) -> dict[str, Any]:
        """Hybrid Vector + BM25 recall across memories/resources with ACL & session dedup."""
        target_space = _resolve_space(space_id, cfg)
        payload: dict[str, Any] = {
            "query": query,
            "budget_tokens": budget_tokens,
            "top_k": top_k,
            "include_profile": include_profile,
            "search_mode": search_mode,
        }
        if subject_id is not None:
            payload["subject_id"] = subject_id
        if as_of is not None:
            payload["as_of"] = as_of
        if uri_prefix is not None:
            payload["uri_prefix"] = uri_prefix
        if session_id is not None:
            payload["session_id"] = session_id
        if max_per_source is not None:
            payload["max_per_source"] = max_per_source

        filters: dict[str, Any] = {}
        if fact_types is not None:
            filters["fact_types"] = fact_types
        if visibilities is not None:
            filters["visibilities"] = visibilities
        if min_confidence is not None:
            filters["min_confidence"] = min_confidence
        if tags is not None:
            filters["tags"] = tags
        if filters:
            payload["filters"] = filters

        path = f"/v1/spaces/{_encode_segment(target_space)}/recall"
        return await _request_json(client_factory, cfg, "POST", path, json_body=payload)

    @server.tool()
    async def memory_retain(
        content: str,
        space_id: str | None = None,
        visibility: str = "private",
        occurred_at: str | None = None,
        uri_hint: str | None = None,
        kind: str = "conversation",
        subject_id: str | None = None,
        task_type: str = "memory",
        tags: list[str] | None = None,
        external_ref: str | None = None,
    ) -> dict[str, Any]:
        """Persist durable memories or rag_only documents (sync WriteGuard + controlled tags)."""
        target_space = _resolve_space(space_id, cfg)
        payload: dict[str, Any] = {
            "content": content,
            "visibility": visibility,
            "kind": kind,
            "task_type": task_type,
        }
        if occurred_at is not None:
            payload["occurred_at"] = occurred_at
        if uri_hint is not None:
            payload["uri_hint"] = uri_hint
        if subject_id is not None:
            payload["subject_id"] = subject_id
        if tags is not None:
            payload["tags"] = tags
        if external_ref is not None:
            payload["external_ref"] = external_ref

        path = f"/v1/spaces/{_encode_segment(target_space)}/retain"
        return await _request_json(client_factory, cfg, "POST", path, json_body=payload)

    @server.tool()
    async def memory_browse(
        uri: str = "mem://",
        tier: str = "L1",
        space_id: str | None = None,
        as_of: str | None = None,
        list_children: bool = False,
    ) -> dict[str, Any]:
        """Browse mem:// virtual directory progressively: list children or read L0/L1/L2."""
        target_space = _resolve_space(space_id, cfg)
        params: dict[str, Any] = {"space_id": target_space, "uri": uri}
        if as_of is not None:
            params["as_of"] = as_of
        if list_children:
            return await _request_json(client_factory, cfg, "GET", "/v1/uri/ls", params=params)
        params["tier"] = tier
        return await _request_json(client_factory, cfg, "GET", "/v1/uri/read", params=params)

    @server.tool()
    async def memory_forget(
        memory_id: str | None = None,
        subject_id: str | None = None,
        space_id: str | None = None,
        reason: str = "user_requested",
        valid_to: str | None = None,
        dry_run: bool = False,
        issue_certificate: bool = False,
    ) -> dict[str, Any]:
        """Invalidate a memory item OR preview/cascade-erase a subject (specify exactly one)."""
        has_memory = bool(memory_id and memory_id.strip())
        has_subject = bool(subject_id and subject_id.strip())
        if has_memory == has_subject:
            raise MemoHubToolError(
                "memory_forget requires exactly one of 'memory_id' or 'subject_id'."
            )

        if has_memory:
            if dry_run or issue_certificate:
                raise MemoHubToolError(
                    "dry_run and issue_certificate are only supported with 'subject_id'."
                )
            assert memory_id is not None
            payload: dict[str, Any] = {"reason": reason}
            if valid_to is not None:
                payload["valid_to"] = valid_to
            path = f"/v1/memories/{_encode_segment(memory_id)}:invalidate"
            return await _request_json(client_factory, cfg, "POST", path, json_body=payload)

        assert subject_id is not None
        path = f"/v1/subjects/{_encode_segment(subject_id)}/erasure"
        if dry_run or issue_certificate:
            erasure_body: dict[str, Any] = {
                "space_id": space_id,
                "dry_run": dry_run,
                "reason": reason,
            }
            return await _request_json(client_factory, cfg, "POST", path, json_body=erasure_body)
        params = {"space_id": space_id} if space_id is not None else None
        return await _request_json(client_factory, cfg, "DELETE", path, params=params)

    @server.tool()
    async def memory_slot_get(
        space_id: str | None = None,
        slot_key: str = "",
        subject_id: str | None = None,
        prefix: str | None = None,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        """Read one structured slot by slot_key, or list slots by prefix/subject/as_of."""
        target_space = _resolve_space(space_id, cfg)
        params: dict[str, Any] = {}
        if subject_id is not None:
            params["subject_id"] = subject_id
        if as_of is not None:
            params["as_of"] = as_of
        if slot_key.strip():
            path = (
                f"/v1/spaces/{_encode_segment(target_space)}"
                f"/slots/{_encode_segment(slot_key)}"
            )
            return await _request_json(
                client_factory, cfg, "GET", path, params=params or None
            )
        if prefix is not None:
            params["prefix"] = prefix
        path = f"/v1/spaces/{_encode_segment(target_space)}/slots"
        return await _request_json(client_factory, cfg, "GET", path, params=params or None)

    @server.tool()
    async def memory_slot_set(
        slot_key: str,
        value: Any,
        space_id: str | None = None,
        subject_id: str | None = None,
        expected_version: int | None = None,
        visibility: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        """Write or CAS-update a structured memory_slot (pass expected_version for locking)."""
        if not slot_key or not slot_key.strip():
            raise MemoHubToolError("memory_slot_set requires a non-empty 'slot_key'.")
        target_space = _resolve_space(space_id, cfg)
        payload: dict[str, Any] = {"value": value, "reason": reason}
        if subject_id is not None:
            payload["subject_id"] = subject_id
        if expected_version is not None:
            payload["expected_version"] = expected_version
        if visibility is not None:
            payload["visibility"] = visibility
        path = (
            f"/v1/spaces/{_encode_segment(target_space)}"
            f"/slots/{_encode_segment(slot_key)}"
        )
        return await _request_json(client_factory, cfg, "PUT", path, json_body=payload)

    @server.tool()
    async def memory_review_list(
        space_id: str | None = None,
        status: str | None = "pending",
        kind: str | None = None,
        subject_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List caller-visible review_queue proposals in a space (SQL ACL isolated)."""
        target_space = _resolve_space(space_id, cfg)
        params: dict[str, Any] = {"limit": limit}
        if status is not None and status.strip():
            params["status"] = status.strip()
        if kind is not None and kind.strip():
            params["kind"] = kind.strip()
        if subject_id is not None:
            params["subject_id"] = subject_id
        path = f"/v1/spaces/{_encode_segment(target_space)}/reviews"
        return await _request_json(client_factory, cfg, "GET", path, params=params)

    @server.tool()
    async def memory_review_decide(
        review_id: str,
        action: str,
        space_id: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        """Execute approve, reject, retract, or cancel on a review_queue item."""
        if not review_id or not review_id.strip():
            raise MemoHubToolError("memory_review_decide requires a non-empty 'review_id'.")
        normalized_action = (action or "").strip().lower()
        if normalized_action not in {"approve", "reject", "retract", "cancel"}:
            raise MemoHubToolError(
                "memory_review_decide 'action' must be one of: approve, reject, retract, cancel."
            )
        target_space = _resolve_space(space_id, cfg)
        path = (
            f"/v1/spaces/{_encode_segment(target_space)}"
            f"/reviews/{_encode_segment(review_id)}:{normalized_action}"
        )
        return await _request_json(
            client_factory, cfg, "POST", path, json_body={"reason": reason}
        )

    @server.tool()
    async def memory_reflect(
        query: str,
        space_id: str | None = None,
        subject_id: str | None = None,
        as_of: str | None = None,
        budget_tokens: int = 3072,
        max_hops: int = 2,
        top_k: int = 8,
        include_profile: bool = True,
        include_slots: bool = True,
        uri_prefix: str | None = None,
        save_as_observation: bool = False,
        visibility: str | None = None,
    ) -> dict[str, Any]:
        """Synthesize a cited answer across <=3 authorized hops (read-only by default)."""
        if not query or not query.strip():
            raise MemoHubToolError("memory_reflect requires a non-empty 'query'.")
        if isinstance(max_hops, bool) or not (0 <= max_hops <= 3):
            raise MemoHubToolError(
                "memory_reflect 'max_hops' must be an integer between 0 and 3."
            )
        target_space = _resolve_space(space_id, cfg)
        payload: dict[str, Any] = {
            "query": query,
            "budget_tokens": budget_tokens,
            "max_hops": max_hops,
            "top_k": top_k,
            "include_profile": include_profile,
            "include_slots": include_slots,
            "save_as_observation": save_as_observation,
        }
        if subject_id is not None:
            payload["subject_id"] = subject_id
        if as_of is not None:
            payload["as_of"] = as_of
        if uri_prefix is not None:
            payload["uri_prefix"] = uri_prefix
        if visibility is not None:
            payload["visibility"] = visibility

        path = f"/v1/spaces/{_encode_segment(target_space)}/reflect"
        return await _request_json(client_factory, cfg, "POST", path, json_body=payload)

    @server.tool()
    async def memory_erasure_certificate(
        request_id: str | None = None,
        verify: bool = False,
        space_id: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """List, fetch, or HMAC-SHA256 verify signed deletion certificates (zero plaintext PII)."""
        has_request_id = bool(request_id and request_id.strip())
        if has_request_id:
            assert request_id is not None
            clean_id = request_id.strip()
            if verify:
                path = f"/v1/erasure-requests/{_encode_segment(clean_id)}:verify"
                return await _request_json(client_factory, cfg, "POST", path)
            path = f"/v1/erasure-requests/{_encode_segment(clean_id)}"
            return await _request_json(client_factory, cfg, "GET", path)

        if verify:
            raise MemoHubToolError(
                "memory_erasure_certificate requires 'request_id' when verify=True."
            )
        params: dict[str, Any] = {"limit": limit}
        if space_id is not None and space_id.strip():
            params["space_id"] = space_id.strip()
        return await _request_json(
            client_factory, cfg, "GET", "/v1/erasure-requests", params=params
        )

    @server.tool()
    async def memory_grep(
        pattern: str,
        space_id: str | None = None,
        uri_prefix: str = "mem://",
        regex: bool = False,
        case_sensitive: bool = False,
        as_of: str | None = None,
        include_kinds: list[str] | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Exact or regex grep across ACL/RLS-authorized memories, resources, refs, and slots."""
        if not pattern or not pattern.strip():
            raise MemoHubToolError("memory_grep requires a non-empty 'pattern'.")
        target_space = _resolve_space(space_id, cfg)
        payload: dict[str, Any] = {
            "space_id": target_space,
            "pattern": pattern,
            "uri_prefix": uri_prefix,
            "regex": regex,
            "case_sensitive": case_sensitive,
            "limit": limit,
        }
        if as_of is not None:
            payload["as_of"] = as_of
        if include_kinds is not None:
            payload["include_kinds"] = include_kinds
        return await _request_json(client_factory, cfg, "POST", "/v1/uri/grep", json_body=payload)

    @server.tool()
    async def memory_compact_context(
        messages: list[dict[str, Any]],
        goal: str = "",
        next_action: str = "",
        budget_tokens: int = 2048,
        keep_recent_turns: int = 4,
        space_id: str | None = None,
        subject_id: str | None = None,
        visibility: str | None = None,
        use_decision_model: bool = False,
    ) -> dict[str, Any]:
        """Goal-aware context compaction preserving protected turns and offloading tool logs."""
        if not messages:
            raise MemoHubToolError("memory_compact_context requires non-empty 'messages'.")
        target_space = _resolve_space(space_id, cfg)
        payload: dict[str, Any] = {
            "messages": messages,
            "goal": goal,
            "next_action": next_action,
            "budget_tokens": budget_tokens,
            "keep_recent_turns": keep_recent_turns,
            "use_decision_model": use_decision_model,
        }
        if subject_id is not None:
            payload["subject_id"] = subject_id
        if visibility is not None:
            payload["visibility"] = visibility
        path = f"/v1/spaces/{_encode_segment(target_space)}/compact-context"
        return await _request_json(client_factory, cfg, "POST", path, json_body=payload)

    @server.tool()
    async def memory_read_attachment(
        attachment_id: str | None = None,
        space_id: str | None = None,
        tier: str = "L1",
        include_uri_view: bool = False,
        modality: str | None = None,
        parse_status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Read one multimodal attachment (with optional L0/L1/L2 URI view) or list attachments."""
        normalized_tier = (tier or "").strip().upper()
        if normalized_tier not in {"L0", "L1", "L2"}:
            raise MemoHubToolError(
                "memory_read_attachment 'tier' must be one of: L0, L1, L2."
            )

        if attachment_id is not None and attachment_id.strip():
            clean_id = _validate_path_id(attachment_id, field_name="attachment_id")
            record = await _request_json(
                client_factory,
                cfg,
                "GET",
                f"/v1/attachments/{_encode_segment(clean_id)}",
            )
            if include_uri_view:
                uri_path = record.get("uri_path")
                if isinstance(uri_path, str) and uri_path.strip():
                    resolved_space = record.get("space_id") or _resolve_space(space_id, cfg)
                    uri_view = await _request_json(
                        client_factory,
                        cfg,
                        "GET",
                        "/v1/uri/read",
                        params={
                            "space_id": resolved_space,
                            "uri": uri_path,
                            "tier": normalized_tier,
                        },
                    )
                    return {**record, "uri_view": uri_view}
            return record

        target_space = _resolve_space(space_id, cfg)
        params: dict[str, Any] = {"limit": limit}
        if modality is not None and modality.strip():
            params["modality"] = modality.strip()
        if parse_status is not None and parse_status.strip():
            params["parse_status"] = parse_status.strip()
        path = f"/v1/spaces/{_encode_segment(target_space)}/attachments"
        return await _request_json(client_factory, cfg, "GET", path, params=params)

    @server.tool()
    async def memory_connector_status(
        connector_id: str | None = None,
        space_id: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        include_cursors: bool = True,
        cursor_status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Inspect one sync connector (with optional cursors) or list space sync connectors."""
        if connector_id is not None and connector_id.strip():
            clean_id = _validate_path_id(connector_id, field_name="connector_id")
            conn_data = await _request_json(
                client_factory,
                cfg,
                "GET",
                f"/v1/connectors/{_encode_segment(clean_id)}",
            )
            if not include_cursors:
                return {"connector": conn_data}

            cursor_params: dict[str, Any] = {"limit": limit}
            if cursor_status is not None and cursor_status.strip():
                cursor_params["status"] = cursor_status.strip()
            cursors_data = await _request_json(
                client_factory,
                cfg,
                "GET",
                f"/v1/connectors/{_encode_segment(clean_id)}/cursors",
                params=cursor_params,
            )
            raw_cursors = cursors_data.get("cursors")
            if not isinstance(raw_cursors, list):
                raw_cursors = cursors_data.get("items")
            cursor_list = raw_cursors if isinstance(raw_cursors, list) else []
            return {
                "connector": conn_data,
                "cursors": cursor_list,
                "cursor_count": len(cursor_list),
                "total_cursors": cursors_data.get("total", len(cursor_list)),
            }

        target_space = _resolve_space(space_id, cfg)
        normalized_status = status.strip().lower() if status is not None and status.strip() else ""
        fetch_limit = min(500, max(limit * 4, 200)) if normalized_status else limit
        params: dict[str, Any] = {"limit": fetch_limit}
        if kind is not None and kind.strip():
            params["kind"] = kind.strip()
        if normalized_status:
            params["status"] = normalized_status
        path = f"/v1/spaces/{_encode_segment(target_space)}/connectors"
        data = await _request_json(client_factory, cfg, "GET", path, params=params)
        if normalized_status and isinstance(data.get("connectors"), list):
            filtered = [
                conn
                for conn in data["connectors"]
                if not isinstance(conn, dict)
                or "status" not in conn
                or str(conn.get("status") or "").lower() == normalized_status
            ]
            sliced = filtered[:limit] if limit > 0 else filtered
            return {**data, "connectors": sliced, "total": len(filtered)}
        return data

    return server


async def _send_json_error(
    send: Any,
    status: int,
    detail: str,
    *,
    www_authenticate: bool = False,
) -> None:
    body = json.dumps({"detail": detail}).encode("utf-8")
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if www_authenticate:
        headers.append((b"www-authenticate", b"Bearer"))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


class _BearerAuthASGIApp:
    """Thin ASGI wrapper supporting /mcp/{space_id} path mounting & Bearer/Scoped-Key auth."""

    def __init__(
        self,
        app: Starlette,
        api_key: str,
        *,
        cfg: McpServerConfig | None = None,
        client_factory: Callable[[float], httpx.AsyncClient] | None = None,
    ) -> None:
        self.app = app
        self._api_key = api_key
        self._expected_auth = f"Bearer {api_key}".encode() if api_key else b""
        self._cfg = cfg or McpServerConfig(api_key=api_key)
        self._client_factory = client_factory
        self._base_path = self._cfg.path.rstrip("/") or "/mcp"

    @property
    def router(self) -> Any:
        return self.app.router

    async def _verify_scoped_key(self, auth_str: str, target_space: str) -> int:
        """Delegate mh_sk_ validation to Core REST API (zero core/storage imports)."""
        factory = self._client_factory or (
            lambda t: _default_async_client(self._cfg.base_url, t)
        )
        headers = {
            "X-Tenant-Id": self._cfg.tenant_id,
            "X-User-Id": self._cfg.default_user,
            "X-Agent-Id": self._cfg.agent_id,
            "Authorization": auth_str,
        }
        url = f"{self._cfg.base_url}/v1/uri/ls"
        try:
            async with factory(self._cfg.timeout_s) as client:
                resp = await client.get(
                    url,
                    headers=headers,
                    params={"space_id": target_space, "uri": "mem://"},
                )
            return resp.status_code
        except httpx.HTTPError:
            return 502

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        req_path = str(scope.get("path") or "")
        bound_space: str | None = None
        forwarded_scope = scope
        if req_path.startswith(f"{self._base_path}/"):
            raw_seg = req_path[len(self._base_path) + 1 :]
            if not raw_seg or "/" in raw_seg:
                await _send_json_error(send, 404, "Invalid MCP space mount path")
                return
            decoded = unquote(raw_seg).strip()
            if not decoded or "/" in decoded:
                await _send_json_error(send, 404, "Invalid MCP space mount path")
                return
            bound_space = decoded
            forwarded_scope = dict(scope)
            forwarded_scope["path"] = self._base_path
            if "raw_path" in forwarded_scope:
                forwarded_scope["raw_path"] = self._base_path.encode("utf-8")

        auth_header: bytes | None = None
        for name, value in scope.get("headers", ()):
            if name.lower() == b"authorization":
                auth_header = value
                break

        scoped_auth_str: str | None = None
        if auth_header is not None and auth_header.startswith(b"Bearer mh_sk_"):
            candidate_auth = auth_header.decode("utf-8", errors="ignore").strip()
            target_space = bound_space or self._cfg.default_space
            status_code = await self._verify_scoped_key(candidate_auth, target_space)
            if status_code == 401:
                await _send_json_error(
                    send,
                    401,
                    "Invalid, expired, or revoked scoped API key",
                    www_authenticate=True,
                )
                return
            if status_code == 403:
                await _send_json_error(
                    send,
                    403,
                    f"Scoped API key is not authorized for space {target_space!r}",
                )
                return
            if status_code >= 400:
                await _send_json_error(
                    send,
                    status_code,
                    "Scoped API key verification failed against MemoHub Core",
                )
                return
            scoped_auth_str = candidate_auth
        elif self._api_key:
            if auth_header is None or not hmac.compare_digest(auth_header, self._expected_auth):
                await _send_json_error(
                    send, 401, "Invalid or missing API key", www_authenticate=True
                )
                return

        space_token = (
            _REQUEST_SPACE_OVERRIDE.set(bound_space) if bound_space is not None else None
        )
        auth_token = (
            _REQUEST_AUTH_OVERRIDE.set(scoped_auth_str) if scoped_auth_str is not None else None
        )
        try:
            await self.app(forwarded_scope, receive, send)
        finally:
            if auth_token is not None:
                _REQUEST_AUTH_OVERRIDE.reset(auth_token)
            if space_token is not None:
                _REQUEST_SPACE_OVERRIDE.reset(space_token)


def build_streamable_http_app(
    config: McpServerConfig | None = None,
    *,
    client_factory: Callable[[float], httpx.AsyncClient] | None = None,
    stateless_http: bool = True,
    json_response: bool = True,
) -> Starlette | _BearerAuthASGIApp:
    """Build Streamable HTTP ASGI app with /mcp/{space_id} mounting & Bearer/Scoped-Key auth."""
    cfg = config or McpServerConfig.from_env()
    server = create_mcp_server(cfg, client_factory=client_factory)
    starlette_app = server.streamable_http_app(
        streamable_http_path=cfg.path,
        json_response=json_response,
        stateless_http=stateless_http,
        host=cfg.host,
    )
    return _BearerAuthASGIApp(
        starlette_app,
        cfg.api_key,
        cfg=cfg,
        client_factory=client_factory,
    )


_DEFAULT_CONFIG = McpServerConfig.from_env()
mcp = create_mcp_server(_DEFAULT_CONFIG)


def parse_args(
    argv: list[str] | None = None,
    *,
    defaults: McpServerConfig | None = None,
) -> argparse.Namespace:
    cfg = defaults or McpServerConfig.from_env()
    parser = argparse.ArgumentParser(
        description="MemoHub thin MCP Server (stdio and Streamable HTTP)"
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default=cfg.transport if cfg.transport in ("stdio", "streamable-http") else "stdio",
        help="MCP transport mode (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default=cfg.host,
        help="Bind host for streamable-http transport",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=cfg.port,
        help="Bind port for streamable-http transport",
    )
    parser.add_argument(
        "--path",
        default=cfg.path,
        help="HTTP route path for streamable-http transport (default: /mcp)",
    )
    args = parser.parse_args(argv)
    args.path = _normalize_http_path(args.path)
    return args


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> None:
    _configure_utf8_stdio()
    cfg = McpServerConfig.from_env()
    args = parse_args(argv, defaults=cfg)
    if args.transport == "streamable-http":
        normalized_path = _normalize_http_path(args.path)
        http_cfg = replace(
            cfg,
            transport="streamable-http",
            host=args.host,
            port=args.port,
            path=normalized_path,
        )
        uvicorn.run(
            build_streamable_http_app(http_cfg),
            host=http_cfg.host,
            port=http_cfg.port,
        )
        return
    server = mcp if cfg == _DEFAULT_CONFIG else create_mcp_server(cfg)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()

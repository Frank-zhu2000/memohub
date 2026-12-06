"""Pure-HTTP async client for MemoHub external sync connectors (zero core/DB imports)."""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from memohub.exceptions import MemoHubError
from memohub.models import (
    MAX_ENTITY_TAGS,
    ConnectorKind,
    SyncCursorStatus,
    Visibility,
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_BEARER_RE = re.compile(r"(?i)\bBearer\s+\S+")
_MAX_TOMBSTONE_BATCH = 500


class ConnectorHttpError(MemoHubError, RuntimeError):
    """Raised when a MemoHub connector HTTP call fails (secrets always redacted)."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code: int | None = status_code


def _encode_seg(value: str) -> str:
    """Percent-encode a path segment while keeping RFC 3986 ':' intact (e.g. 'personal:owner')."""
    return quote(value, safe=":")


def _redact_secret(text: str, secret: str) -> str:
    cleaned = text
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return _BEARER_RE.sub("Bearer [REDACTED]", cleaned)


def _clean_tags(tags: Sequence[str] | None) -> list[str]:
    if not tags:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        cleaned = str(raw).strip().lower()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
        if len(result) >= MAX_ENTITY_TAGS:
            break
    return result


def _serialize_dt(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    cleaned = value.strip()
    return cleaned or None


def _build_async_client(
    base_url: str,
    timeout_s: float,
    transport: httpx.AsyncBaseTransport | None,
) -> httpx.AsyncClient:
    if transport is not None:
        return httpx.AsyncClient(transport=transport, timeout=timeout_s, trust_env=False)
    host = (urlsplit(base_url).hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        return httpx.AsyncClient(timeout=timeout_s, trust_env=False)
    try:
        return httpx.AsyncClient(timeout=timeout_s)
    except httpx.InvalidURL:
        return httpx.AsyncClient(timeout=timeout_s, trust_env=False)


@dataclass(slots=True)
class ConnectorConnectionConfig:
    """Connection and zero-trust identity headers for pure-HTTP MemoHub connectors."""

    base_url: str = "http://127.0.0.1:8765"
    tenant_id: str = "local"
    user_id: str = "owner"
    agent_id: str = "connector"
    roles: tuple[str, ...] = ("owner",)
    api_key: str = field(default="", repr=False)
    timeout_s: float = 30.0

    def __post_init__(self) -> None:
        self.base_url = self.base_url.strip().rstrip("/")
        if isinstance(self.roles, str):
            self.roles = tuple(r.strip() for r in self.roles.split(",") if r.strip())
        else:
            self.roles = tuple(str(r).strip() for r in self.roles if str(r).strip())
        if self.timeout_s <= 0:
            raise ValueError("timeout_s must be positive")

    @classmethod
    def from_env(cls) -> ConnectorConnectionConfig:
        raw_roles = (os.getenv("MEMOHUB_ROLES") or "owner").strip()
        roles = tuple(r.strip() for r in raw_roles.split(",") if r.strip()) or ("owner",)
        raw_timeout = (os.getenv("MEMOHUB_CONNECTOR_TIMEOUT_S") or "").strip()
        return cls(
            base_url=(os.getenv("MEMOHUB_URL") or "http://127.0.0.1:8765").rstrip("/"),
            tenant_id=(os.getenv("MEMOHUB_TENANT_ID") or "local").strip(),
            user_id=(os.getenv("MEMOHUB_USER_ID") or "owner").strip(),
            agent_id=(os.getenv("MEMOHUB_AGENT_ID") or "connector").strip(),
            roles=roles,
            api_key=os.getenv("MEMOHUB_API_KEY", ""),
            timeout_s=float(raw_timeout) if raw_timeout else 30.0,
        )


class MemoHubConnectorClient:
    """Async pure-HTTP client talking exclusively to MemoHub `/v1/*` REST APIs."""

    def __init__(
        self,
        config: ConnectorConnectionConfig | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config or ConnectorConnectionConfig()
        self._client = _build_async_client(
            self.config.base_url,
            self.config.timeout_s,
            transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> MemoHubConnectorClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "X-Tenant-Id": self.config.tenant_id,
            "X-User-Id": self.config.user_id,
            "X-Agent-Id": self.config.agent_id,
        }
        if self.config.roles:
            headers["X-Roles"] = ",".join(self.config.roles)
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        return headers

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.config.base_url}{path}"
        try:
            resp = await self._client.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
                data=data,
                files=files,
            )
        except httpx.HTTPError as exc:
            raise ConnectorHttpError(
                _redact_secret(
                    f"Transport error ({type(exc).__name__}) calling {method} {path}",
                    self.config.api_key,
                )
            ) from exc

        if resp.is_error:
            detail: Any = resp.text[:300]
            try:
                err_body = resp.json()
                if isinstance(err_body, dict) and "detail" in err_body:
                    detail = err_body["detail"]
            except ValueError:
                pass
            raise ConnectorHttpError(
                _redact_secret(
                    f"HTTP {resp.status_code} calling {method} {path}: {detail}",
                    self.config.api_key,
                ),
                status_code=resp.status_code,
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            raise ConnectorHttpError(
                f"Invalid JSON response ({resp.status_code}) from {method} {path}",
                status_code=resp.status_code,
            ) from exc
        if not isinstance(payload, dict):
            raise ConnectorHttpError(
                f"Expected JSON object ({resp.status_code}) from {method} {path}",
                status_code=resp.status_code,
            )
        return payload

    async def ensure_connector(
        self,
        space_id: str,
        *,
        kind: ConnectorKind | str,
        name: str,
        subject_id: str | None = None,
        visibility: Visibility | str = Visibility.PRIVATE,
        uri_path: str = "mem://connectors/",
        credential_ref: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Register or update a sync connector via POST /v1/spaces/{space_id}/connectors."""
        kind_val = kind.value if isinstance(kind, ConnectorKind) else str(kind)
        vis_val = visibility.value if isinstance(visibility, Visibility) else str(visibility)
        body: dict[str, Any] = {
            "kind": kind_val,
            "name": name,
            "subject_id": subject_id,
            "visibility": vis_val,
            "uri_path": uri_path,
            "credential_ref": credential_ref,
            "config": dict(config or {}),
        }
        path = f"/v1/spaces/{_encode_seg(space_id)}/connectors"
        payload = await self._request_json("POST", path, json_body=body)
        if not payload.get("id"):
            raise ConnectorHttpError(
                f"Connector registration response from {path} is missing 'id'"
            )
        return payload

    async def list_active_cursors(
        self,
        connector_id: str,
        *,
        status: SyncCursorStatus | str = SyncCursorStatus.ACTIVE,
        page_size: int = 500,
    ) -> list[dict[str, Any]]:
        """Fetch all matching cursors for a connector, automatically handling pagination."""
        limit = max(1, min(int(page_size), 500))
        offset = 0
        status_val = status.value if isinstance(status, SyncCursorStatus) else str(status)
        path = f"/v1/connectors/{_encode_seg(connector_id)}/cursors"
        collected: list[dict[str, Any]] = []

        while True:
            payload = await self._request_json(
                "GET",
                path,
                params={"status": status_val, "limit": limit, "offset": offset},
            )
            raw_cursors = payload.get("cursors")
            batch = (
                [item for item in raw_cursors if isinstance(item, dict)]
                if isinstance(raw_cursors, list)
                else []
            )
            collected.extend(batch)
            total = int(payload.get("total", len(collected)))
            if not batch or offset + len(batch) >= total:
                break
            offset += len(batch)

        return collected

    async def upsert_cursor(
        self,
        connector_id: str,
        *,
        external_id: str,
        external_etag: str = "",
        content_sha256: str = "",
        resource_id: str | None = None,
        attachment_id: str | None = None,
        source_id: str | None = None,
        uri_path: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Upsert a single sync cursor via PUT /v1/connectors/{connector_id}/cursors."""
        body: dict[str, Any] = {
            "external_id": external_id,
            "external_etag": external_etag,
            "content_sha256": content_sha256,
            "resource_id": resource_id,
            "attachment_id": attachment_id,
            "source_id": source_id,
            "uri_path": uri_path,
            "metadata": dict(metadata or {}),
        }
        path = f"/v1/connectors/{_encode_seg(connector_id)}/cursors"
        return await self._request_json("PUT", path, json_body=body)

    async def tombstone(
        self,
        connector_id: str,
        external_ids: Sequence[str],
        *,
        reason: str = "upstream_deleted",
    ) -> dict[str, Any]:
        """Mark deleted upstream external IDs as tombstoned (chunked <= 500 per request)."""
        unique_ids: list[str] = []
        seen: set[str] = set()
        for raw in external_ids:
            cleaned = str(raw).strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                unique_ids.append(cleaned)

        totals: dict[str, Any] = {
            "connector_id": connector_id,
            "tombstoned_cursors": 0,
            "deleted_resources": 0,
            "deleted_attachments": 0,
            "invalidated_memories": 0,
            "retracted_observations": 0,
            "recalculated_observations": 0,
        }
        if not unique_ids:
            return totals

        path = f"/v1/connectors/{_encode_seg(connector_id)}:tombstone"
        counter_keys = (
            "tombstoned_cursors",
            "deleted_resources",
            "deleted_attachments",
            "invalidated_memories",
            "retracted_observations",
            "recalculated_observations",
        )
        for start in range(0, len(unique_ids), _MAX_TOMBSTONE_BATCH):
            batch = unique_ids[start : start + _MAX_TOMBSTONE_BATCH]
            resp = await self._request_json(
                "POST",
                path,
                json_body={"external_ids": batch, "reason": reason[:256]},
            )
            for key in counter_keys:
                totals[key] += int(resp.get(key, 0))
        return totals

    async def _retain(
        self,
        space_id: str,
        *,
        content: str,
        task_type: str,
        subject_id: str | None = None,
        visibility: Visibility | str = Visibility.PRIVATE,
        title: str | None = None,
        uri_hint: str | None = None,
        tags: Sequence[str] = (),
        media_type: str = "text/markdown",
        external_ref: str | None = None,
        occurred_at: datetime | str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        vis_val = visibility.value if isinstance(visibility, Visibility) else str(visibility)
        body: dict[str, Any] = {
            "content": content,
            "subject_id": subject_id,
            "visibility": vis_val,
            "task_type": task_type,
            "title": title,
            "uri_hint": uri_hint,
            "tags": _clean_tags(tags),
            "media_type": media_type,
            "external_ref": external_ref,
            "occurred_at": _serialize_dt(occurred_at),
            "metadata": dict(metadata or {}),
        }
        path = f"/v1/spaces/{_encode_seg(space_id)}/retain"
        return await self._request_json("POST", path, json_body=body)

    async def retain_resource(
        self,
        space_id: str,
        *,
        content: str,
        subject_id: str | None = None,
        visibility: Visibility | str = Visibility.PRIVATE,
        title: str | None = None,
        uri_hint: str | None = None,
        tags: Sequence[str] = (),
        media_type: str = "text/markdown",
        external_ref: str | None = None,
        occurred_at: datetime | str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Ingest a document/code resource via POST /v1/spaces/{space_id}/retain (rag_only)."""
        return await self._retain(
            space_id,
            content=content,
            task_type="rag_only",
            subject_id=subject_id,
            visibility=visibility,
            title=title,
            uri_hint=uri_hint,
            tags=tags,
            media_type=media_type,
            external_ref=external_ref,
            occurred_at=occurred_at,
            metadata=metadata,
        )

    async def retain_memory(
        self,
        space_id: str,
        *,
        content: str,
        subject_id: str | None = None,
        visibility: Visibility | str = Visibility.PRIVATE,
        title: str | None = None,
        uri_hint: str | None = None,
        tags: Sequence[str] = (),
        media_type: str = "text/markdown",
        external_ref: str | None = None,
        occurred_at: datetime | str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Enqueue a memory source via POST /v1/spaces/{space_id}/retain (memory)."""
        return await self._retain(
            space_id,
            content=content,
            task_type="memory",
            subject_id=subject_id,
            visibility=visibility,
            title=title,
            uri_hint=uri_hint,
            tags=tags,
            media_type=media_type,
            external_ref=external_ref,
            occurred_at=occurred_at,
            metadata=metadata,
        )

    async def upload_attachment(
        self,
        space_id: str,
        *,
        filename: str,
        content: bytes,
        media_type: str = "application/octet-stream",
        subject_id: str | None = None,
        visibility: Visibility | str = Visibility.PRIVATE,
        ingest_mode: str | None = "rag_only",
        parse_mode: str = "auto",
        tags: Sequence[str] = (),
        uri_hint: str | None = None,
        prompt_hint: str | None = None,
    ) -> dict[str, Any]:
        """Upload a binary attachment via multipart POST /v1/spaces/{space_id}/attachments."""
        vis_val = visibility.value if isinstance(visibility, Visibility) else str(visibility)
        form_data: dict[str, str] = {
            "visibility": vis_val,
            "parse_mode": parse_mode,
        }
        if subject_id is not None:
            form_data["subject_id"] = subject_id
        if ingest_mode is not None:
            form_data["ingest_mode"] = ingest_mode
        cleaned_tags = _clean_tags(tags)
        if cleaned_tags:
            form_data["tags"] = ",".join(cleaned_tags)
        if uri_hint is not None:
            form_data["uri_hint"] = uri_hint
        if prompt_hint is not None:
            form_data["prompt_hint"] = prompt_hint

        files = {"file": (filename, content, media_type)}
        path = f"/v1/spaces/{_encode_seg(space_id)}/attachments"
        return await self._request_json("POST", path, data=form_data, files=files)

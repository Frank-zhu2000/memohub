"""Pure-HTTP Feishu/Lark incremental sync connector for MemoHub (zero core/DB imports)."""

from __future__ import annotations

import hashlib
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

from memohub.connectors.github_sync import (
    MAX_UPSTREAM_RESPONSE_BYTES,
    _bounded_upstream_request,
    _build_upstream_client,
    _parse_json_bytes,
    _redact_secrets,
    _resolve_env_credential,
    _validate_base_url_syntax,
    _validate_required_credential_ref,
    _validate_upstream_base_url,
)
from memohub.connectors.http_client import ConnectorHttpError, MemoHubConnectorClient
from memohub.connectors.watch import _normalize_uri_prefix
from memohub.exceptions import InvalidInputError
from memohub.models import ConnectorKind, Visibility

_FEISHU_PAGE_SIZE: int = 50
_MAX_PAGES: int = 50
_SUPPORTED_DOC_TYPES: frozenset[str] = frozenset({"docx", "doc"})
_FEISHU_INVALID_TOKEN_CODES: frozenset[int] = frozenset(
    {99991661, 99991663, 99991664, 99991668, 99991671}
)
_FEISHU_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,256}\Z")
_USER_AGENT = "MemoHub-Connector/1.2"


def _validate_feishu_identifier(value: str, *, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned or not _FEISHU_ID_RE.fullmatch(cleaned) or ".." in cleaned:
        raise InvalidInputError(f"Invalid Feishu {field_name}: {value!r}")
    return cleaned


def _format_feishu_timestamp(raw: Any) -> str:
    """Convert Feishu Unix timestamp strings (sec/ms) or ISO strings to ISO-8601 UTC."""
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    if text.isdigit():
        num = int(text)
        if num > 10_000_000_000:
            num = num // 1000
        try:
            return datetime.fromtimestamp(num, tz=UTC).isoformat()
        except (OSError, OverflowError, ValueError):
            return text
    return text


def _parse_iso_dt_or_none(raw: str) -> datetime | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    normalized = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None


def _render_feishu_markdown(
    *,
    title: str,
    source_kind: str,
    content: str,
    url: str = "",
    rev: str = "",
    modified_at: str = "",
) -> str:
    heading = title.strip() or "Untitled Feishu Document"
    lines = [
        f"# {heading}",
        "",
        f"- **Source**: Feishu {source_kind}",
    ]
    if url:
        lines.append(f"- **URL**: {url}")
    if rev:
        lines.append(f"- **Revision**: {rev}")
    if modified_at:
        lines.append(f"- **Updated**: {modified_at}")
    body = content.strip()
    if body:
        lines.extend(["", body])
    lines.append("")
    return "\n".join(lines)


@dataclass(slots=True)
class FeishuSyncConfig:
    """Configuration for the pure-HTTP Feishu/Lark Drive & Wiki Docx sync connector."""

    space_id: str
    connector_name: str = ""
    visibility: Visibility = Visibility.PRIVATE
    app_id_ref: str = "env:FEISHU_APP_ID"
    app_secret_ref: str = "env:FEISHU_APP_SECRET"
    api_base_url: str = "https://open.feishu.cn"
    folder_token: str | None = None
    wiki_space_id: str | None = None
    max_items: int = 200
    tags: tuple[str, ...] = ()
    allow_private_base_url: bool = False
    subject_id: str | None = None
    uri_prefix: str = ""

    def __post_init__(self) -> None:
        self.space_id = self.space_id.strip()
        if not self.space_id:
            raise InvalidInputError("space_id must not be empty.")
        self.folder_token = (
            _validate_feishu_identifier(self.folder_token, field_name="folder_token")
            if self.folder_token and self.folder_token.strip()
            else None
        )
        self.wiki_space_id = (
            _validate_feishu_identifier(self.wiki_space_id, field_name="wiki_space_id")
            if self.wiki_space_id and self.wiki_space_id.strip()
            else None
        )
        if not self.folder_token and not self.wiki_space_id:
            raise ValueError("At least one of folder_token or wiki_space_id must be provided.")
        if self.max_items <= 0:
            raise ValueError("max_items must be positive")
        self.app_id_ref = _validate_required_credential_ref(
            self.app_id_ref, field_name="app_id_ref"
        )
        self.app_secret_ref = _validate_required_credential_ref(
            self.app_secret_ref, field_name="app_secret_ref"
        )
        self.api_base_url = _validate_base_url_syntax(self.api_base_url, label="Feishu")
        self.tags = tuple(str(t).strip() for t in self.tags if str(t).strip())
        self.uri_prefix = _normalize_uri_prefix(self.uri_prefix, "mem://connectors/feishu")


@dataclass(slots=True)
class FeishuSyncReport:
    """Summary returned by a single `FeishuSyncConnector.sync_once()` cycle."""

    connector_id: str
    ingested: int = 0
    updated: int = 0
    skipped: int = 0
    tombstoned: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "connector_id": self.connector_id,
            "ingested": self.ingested,
            "updated": self.updated,
            "skipped": self.skipped,
            "tombstoned": self.tombstoned,
            "errors": list(self.errors),
        }


@dataclass(slots=True)
class _FeishuAuthSession:
    app_id: str
    app_secret: str
    token: str
    secrets: list[str]


@dataclass(slots=True)
class _FeishuDocCandidate:
    external_id: str
    doc_id: str
    source_kind: str  # "drive" | "wiki"
    title: str
    url: str = ""
    rev: str = ""
    modified_at: str = ""
    node_id: str = ""


class FeishuSyncConnector:
    """Pure-HTTP Feishu/Lark Drive & Wiki Docx incremental sync connector."""

    def __init__(
        self,
        client: MemoHubConnectorClient,
        config: FeishuSyncConfig,
        *,
        upstream_transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 30.0,
        max_response_bytes: int = MAX_UPSTREAM_RESPONSE_BYTES,
    ) -> None:
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        if max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")
        self.client = client
        self.config = config
        self._has_custom_transport = upstream_transport is not None
        self._max_response_bytes = int(max_response_bytes)
        _validate_upstream_base_url(
            self.config.api_base_url,
            allow_private_base_url=self.config.allow_private_base_url,
            has_custom_transport=self._has_custom_transport,
            label="Feishu",
        )
        self._upstream = _build_upstream_client(
            timeout_s=timeout_s,
            upstream_transport=upstream_transport,
            allow_private_base_url=self.config.allow_private_base_url,
        )
        self._connector_id: str | None = None
        self._tenant_access_token: str | None = None
        self._tenant_token_expires_at: float = 0.0
        self._cred_fingerprint: str = ""

    async def aclose(self) -> None:
        self._tenant_access_token = None
        self._tenant_token_expires_at = 0.0
        self._cred_fingerprint = ""
        await self._upstream.aclose()

    async def __aenter__(self) -> FeishuSyncConnector:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    def _effective_connector_name(self) -> str:
        if self.config.connector_name.strip():
            return self.config.connector_name.strip()[:128]
        parts: list[str] = []
        if self.config.folder_token:
            parts.append(f"drive-{self.config.folder_token}")
        if self.config.wiki_space_id:
            parts.append(f"wiki-{self.config.wiki_space_id}")
        return f"feishu:{'+'.join(parts)}"[:128]

    async def _ensure_connector(self) -> str:
        if self._connector_id is not None:
            return self._connector_id
        # Store non-secret config only; avoid 'token' key stem rejected by server schema guard.
        cfg_payload: dict[str, Any] = {
            "app_id_ref": self.config.app_id_ref,
            "app_secret_ref": self.config.app_secret_ref,
            "api_base_url": self.config.api_base_url,
            "max_items": self.config.max_items,
        }
        if self.config.folder_token:
            cfg_payload["drive_folder_id"] = self.config.folder_token
        if self.config.wiki_space_id:
            cfg_payload["wiki_space_id"] = self.config.wiki_space_id

        rec = await self.client.ensure_connector(
            self.config.space_id,
            kind=ConnectorKind.FEISHU,
            name=self._effective_connector_name(),
            subject_id=self.config.subject_id,
            visibility=self.config.visibility,
            uri_path=f"{self.config.uri_prefix}/",
            credential_ref=self.config.app_secret_ref,
            config=cfg_payload,
        )
        self._connector_id = str(rec["id"])
        return self._connector_id

    async def _obtain_tenant_access_token(self, app_id: str, app_secret: str) -> str:
        """Exchange app_id/app_secret for an in-memory tenant_access_token."""
        fingerprint = hashlib.sha256(f"{app_id}\x00{app_secret}".encode()).hexdigest()
        now = time.monotonic()
        if (
            self._tenant_access_token
            and self._cred_fingerprint == fingerprint
            and now < self._tenant_token_expires_at
        ):
            return self._tenant_access_token

        url = f"{self.config.api_base_url}/open-apis/auth/v3/tenant_access_token/internal"
        secrets = (app_id, app_secret)
        status, _headers, raw = await _bounded_upstream_request(
            self._upstream,
            "POST",
            url,
            headers={"User-Agent": _USER_AGENT},
            json_body={"app_id": app_id, "app_secret": app_secret},
            secrets=secrets,
            label="Feishu",
            max_bytes=self._max_response_bytes,
        )
        payload = _parse_json_bytes(
            raw,
            status_code=status,
            label="Feishu",
            context="/open-apis/auth/v3/tenant_access_token/internal",
            secrets=secrets,
        )
        if not isinstance(payload, dict):
            raise ConnectorHttpError(
                "Feishu auth returned unexpected non-object JSON",
                status_code=status,
            )
        code = payload.get("code")
        if code != 0:
            msg = str(payload.get("msg") or "unknown error")
            raise ConnectorHttpError(
                _redact_secrets(f"Feishu auth failed (code={code}): {msg}", secrets),
                status_code=status,
            )
        token = str(payload.get("tenant_access_token") or "").strip()
        if not token:
            raise ConnectorHttpError(
                "Feishu auth response missing tenant_access_token",
                status_code=status,
            )
        try:
            expire_s = int(payload.get("expire") or 0)
        except (TypeError, ValueError):
            expire_s = 0
        if expire_s > 0:
            margin = min(60, expire_s // 4)
            self._tenant_access_token = token
            self._tenant_token_expires_at = now + max(1, expire_s - margin)
            self._cred_fingerprint = fingerprint
        else:
            self._tenant_access_token = None
            self._tenant_token_expires_at = 0.0
            self._cred_fingerprint = ""
        return token

    def _invalidate_tenant_token(self) -> None:
        self._tenant_access_token = None
        self._tenant_token_expires_at = 0.0
        self._cred_fingerprint = ""

    async def _feishu_get_data(
        self,
        path: str,
        *,
        auth: _FeishuAuthSession,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.config.api_base_url}{path}"
        for attempt in range(2):
            cur_token = auth.token
            cur_secrets = tuple(auth.secrets)
            try:
                status, _headers, raw = await _bounded_upstream_request(
                    self._upstream,
                    "GET",
                    url,
                    headers={
                        "Authorization": f"Bearer {cur_token}",
                        "User-Agent": _USER_AGENT,
                    },
                    params=params,
                    secrets=cur_secrets,
                    label="Feishu",
                    max_bytes=self._max_response_bytes,
                )
            except ConnectorHttpError as exc:
                if exc.status_code == 401 and attempt == 0:
                    self._invalidate_tenant_token()
                    refreshed = await self._obtain_tenant_access_token(
                        auth.app_id, auth.app_secret
                    )
                    auth.token = refreshed
                    if refreshed and refreshed not in auth.secrets:
                        auth.secrets.append(refreshed)
                    continue
                raise

            payload = _parse_json_bytes(
                raw,
                status_code=status,
                label="Feishu",
                context=path,
                secrets=cur_secrets,
            )
            if not isinstance(payload, dict):
                raise ConnectorHttpError(
                    f"Feishu returned unexpected non-object JSON for {path}",
                    status_code=status,
                )
            code = payload.get("code")
            if code != 0:
                if isinstance(code, int) and code in _FEISHU_INVALID_TOKEN_CODES and attempt == 0:
                    self._invalidate_tenant_token()
                    refreshed = await self._obtain_tenant_access_token(
                        auth.app_id, auth.app_secret
                    )
                    auth.token = refreshed
                    if refreshed and refreshed not in auth.secrets:
                        auth.secrets.append(refreshed)
                    continue
                msg = str(payload.get("msg") or "unknown error")
                raise ConnectorHttpError(
                    _redact_secrets(
                        f"Feishu API error (code={code}) calling {path}: {msg}",
                        cur_secrets,
                    ),
                    status_code=status,
                )
            data = payload.get("data")
            return data if isinstance(data, dict) else {}
        raise ConnectorHttpError(f"Feishu request failed after token refresh for {path}")

    async def _list_drive_docs(
        self,
        folder_token: str,
        *,
        auth: _FeishuAuthSession,
        remaining_budget: int,
    ) -> tuple[list[_FeishuDocCandidate], bool]:
        """List Drive folder docx/doc items; returns (candidates, listing_complete)."""
        candidates: list[_FeishuDocCandidate] = []
        complete = True
        page_token: str | None = None
        pages = 0

        while pages < _MAX_PAGES:
            params: dict[str, Any] = {
                "folder_token": folder_token,
                "page_size": _FEISHU_PAGE_SIZE,
            }
            if page_token:
                params["page_token"] = page_token
            data = await self._feishu_get_data(
                "/open-apis/drive/v1/files",
                auth=auth,
                params=params,
            )
            files = data.get("files")
            if not isinstance(files, list):
                files = []
            has_more = bool(data.get("has_more", False))
            next_token = str(
                data.get("next_page_token") or data.get("page_token") or ""
            ).strip()

            for entry in files:
                if not isinstance(entry, dict):
                    continue
                item_type = str(entry.get("type") or "").strip().lower()
                if item_type not in _SUPPORTED_DOC_TYPES:
                    continue
                doc_id = str(entry.get("token") or "").strip()
                if not doc_id or not _FEISHU_ID_RE.fullmatch(doc_id):
                    continue
                if len(candidates) >= remaining_budget:
                    complete = False
                    return candidates, complete
                candidates.append(
                    _FeishuDocCandidate(
                        external_id=f"feishu:doc:{doc_id}",
                        doc_id=doc_id,
                        source_kind="drive",
                        title=str(entry.get("name") or doc_id).strip(),
                        url=str(entry.get("url") or "").strip(),
                        rev=str(entry.get("rev") or entry.get("revision_id") or "").strip(),
                        modified_at=_format_feishu_timestamp(entry.get("modified_time")),
                    )
                )

            pages += 1
            if not has_more:
                break
            if not next_token or next_token == page_token:
                complete = False
                break
            page_token = next_token
            if pages >= _MAX_PAGES:
                complete = False

        return candidates, complete

    async def _list_wiki_docs(
        self,
        wiki_space_id: str,
        *,
        auth: _FeishuAuthSession,
        remaining_budget: int,
    ) -> tuple[list[_FeishuDocCandidate], bool]:
        """List Wiki space docx/doc nodes (BFS over child nodes); returns (items, complete)."""
        candidates: list[_FeishuDocCandidate] = []
        complete = True
        space_seg = quote(wiki_space_id, safe="")
        path = f"/open-apis/wiki/v2/spaces/{space_seg}/nodes"

        parent_queue: deque[str | None] = deque([None])
        visited_parents: set[str | None] = {None}
        seen_nodes: set[str] = set()
        pages_total = 0

        while parent_queue:
            parent_node = parent_queue.popleft()
            page_token: str | None = None

            while True:
                if pages_total >= _MAX_PAGES:
                    complete = False
                    return candidates, complete
                params: dict[str, Any] = {"page_size": _FEISHU_PAGE_SIZE}
                if parent_node is not None:
                    params["parent_node_token"] = parent_node
                if page_token:
                    params["page_token"] = page_token
                data = await self._feishu_get_data(
                    path,
                    auth=auth,
                    params=params,
                )
                pages_total += 1
                items = data.get("items")
                if not isinstance(items, list):
                    items = []
                has_more = bool(data.get("has_more", False))
                next_token = str(
                    data.get("page_token") or data.get("next_page_token") or ""
                ).strip()

                for entry in items:
                    if not isinstance(entry, dict):
                        continue
                    node_id = str(entry.get("node_token") or "").strip()
                    obj_id = str(entry.get("obj_token") or "").strip()
                    obj_type = str(entry.get("obj_type") or "").strip().lower()
                    if (
                        node_id
                        and _FEISHU_ID_RE.fullmatch(node_id)
                        and ".." not in node_id
                        and bool(entry.get("has_child"))
                        and node_id not in visited_parents
                    ):
                        visited_parents.add(node_id)
                        parent_queue.append(node_id)
                    if obj_type not in _SUPPORTED_DOC_TYPES:
                        continue
                    if (
                        not node_id
                        or not obj_id
                        or not _FEISHU_ID_RE.fullmatch(node_id)
                        or not _FEISHU_ID_RE.fullmatch(obj_id)
                        or node_id in seen_nodes
                    ):
                        continue
                    if len(candidates) >= remaining_budget:
                        complete = False
                        return candidates, complete
                    seen_nodes.add(node_id)
                    candidates.append(
                        _FeishuDocCandidate(
                            external_id=f"feishu:wiki:{node_id}",
                            doc_id=obj_id,
                            source_kind="wiki",
                            title=str(entry.get("title") or node_id).strip(),
                            url=str(entry.get("url") or "").strip(),
                            rev=str(
                                entry.get("rev") or entry.get("revision_id") or ""
                            ).strip(),
                            modified_at=_format_feishu_timestamp(
                                entry.get("obj_edit_time") or entry.get("modified_time")
                            ),
                            node_id=node_id,
                        )
                    )

                if not has_more:
                    break
                if not next_token or next_token == page_token:
                    complete = False
                    break
                page_token = next_token

        return candidates, complete

    async def _sync_doc_candidate(
        self,
        connector_id: str,
        candidate: _FeishuDocCandidate,
        *,
        auth: _FeishuAuthSession,
        active_by_ext: dict[str, dict[str, Any]],
        report: FeishuSyncReport,
    ) -> None:
        doc_seg = quote(candidate.doc_id, safe="")
        data = await self._feishu_get_data(
            f"/open-apis/docx/v1/documents/{doc_seg}/raw_content",
            auth=auth,
        )
        raw_text = str(data.get("content") or "")
        rev = str(
            data.get("rev") or data.get("revision_id") or candidate.rev or ""
        ).strip()
        markdown = _render_feishu_markdown(
            title=candidate.title,
            source_kind="Wiki" if candidate.source_kind == "wiki" else "Drive",
            content=raw_text,
            url=candidate.url,
            rev=rev,
            modified_at=candidate.modified_at,
        )
        content_sha256 = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
        existing = active_by_ext.get(candidate.external_id)
        if existing is not None and existing.get("content_sha256") == content_sha256:
            report.skipped += 1
            return

        if candidate.source_kind == "wiki":
            uri_hint = f"{self.config.uri_prefix}/wiki/{candidate.node_id}.md"[:512]
        else:
            uri_hint = f"{self.config.uri_prefix}/docs/{candidate.doc_id}.md"[:512]
        etag = (rev or candidate.modified_at or "")[:256]
        tags = (*self.config.tags, "feishu", candidate.source_kind)

        retain_resp = await self.client.retain_resource(
            self.config.space_id,
            content=markdown,
            subject_id=self.config.subject_id,
            visibility=self.config.visibility,
            title=candidate.title[:200],
            uri_hint=uri_hint,
            tags=tags,
            media_type="text/markdown",
            external_ref=candidate.external_id,
            occurred_at=_parse_iso_dt_or_none(candidate.modified_at),
            metadata={
                "connector_id": connector_id,
                "connector_kind": ConnectorKind.FEISHU.value,
                "source_kind": candidate.source_kind,
                "doc_id": candidate.doc_id,
                "node_id": candidate.node_id,
                "title": candidate.title,
                "url": candidate.url,
                "rev": rev,
                "remote_updated_at": candidate.modified_at,
                "content_sha256": content_sha256,
            },
        )
        await self.client.upsert_cursor(
            connector_id,
            external_id=candidate.external_id,
            external_etag=etag,
            content_sha256=content_sha256,
            resource_id=retain_resp.get("resource_id"),
            source_id=retain_resp.get("source_id"),
            uri_path=uri_hint,
            metadata={
                "connector_kind": ConnectorKind.FEISHU.value,
                "source_kind": candidate.source_kind,
                "title": candidate.title,
                "url": candidate.url,
                "rev": rev,
                "remote_updated_at": candidate.modified_at,
            },
        )
        if existing is not None:
            report.updated += 1
        else:
            report.ingested += 1

    async def sync_once(self) -> FeishuSyncReport:
        """Run one incremental Feishu Drive/Wiki sync cycle with deletion tombstones."""
        _validate_upstream_base_url(
            self.config.api_base_url,
            allow_private_base_url=self.config.allow_private_base_url,
            has_custom_transport=self._has_custom_transport,
            label="Feishu",
        )
        app_id = _resolve_env_credential(self.config.app_id_ref, field_name="app_id_ref")
        app_secret = _resolve_env_credential(
            self.config.app_secret_ref, field_name="app_secret_ref"
        )
        tenant_token = await self._obtain_tenant_access_token(app_id, app_secret)
        auth = _FeishuAuthSession(
            app_id=app_id,
            app_secret=app_secret,
            token=tenant_token,
            secrets=[app_id, app_secret, tenant_token],
        )

        connector_id = await self._ensure_connector()
        report = FeishuSyncReport(connector_id=connector_id)

        active_cursors = await self.client.list_active_cursors(connector_id)
        active_by_ext: dict[str, dict[str, Any]] = {
            str(cur["external_id"]): cur
            for cur in active_cursors
            if cur.get("external_id")
        }

        remaining_budget = self.config.max_items
        seen_drive_ids: set[str] = set()
        seen_wiki_ids: set[str] = set()
        drive_complete = False
        wiki_complete = False

        # 1. Drive folder documents
        if self.config.folder_token and remaining_budget > 0:
            try:
                drive_docs, drive_complete = await self._list_drive_docs(
                    self.config.folder_token,
                    auth=auth,
                    remaining_budget=remaining_budget,
                )
                remaining_budget = max(0, remaining_budget - len(drive_docs))
                for candidate in drive_docs:
                    seen_drive_ids.add(candidate.external_id)
                    try:
                        await self._sync_doc_candidate(
                            connector_id,
                            candidate,
                            auth=auth,
                            active_by_ext=active_by_ext,
                            report=report,
                        )
                    except ConnectorHttpError as exc:
                        report.errors.append(
                            _redact_secrets(
                                f"{candidate.external_id}: {exc}", tuple(auth.secrets)
                            )
                        )
            except ConnectorHttpError as exc:
                drive_complete = False
                report.errors.append(_redact_secrets(f"drive: {exc}", tuple(auth.secrets)))

        # 2. Wiki space documents
        if self.config.wiki_space_id and remaining_budget > 0:
            try:
                wiki_docs, wiki_complete = await self._list_wiki_docs(
                    self.config.wiki_space_id,
                    auth=auth,
                    remaining_budget=remaining_budget,
                )
                remaining_budget = max(0, remaining_budget - len(wiki_docs))
                for candidate in wiki_docs:
                    seen_wiki_ids.add(candidate.external_id)
                    try:
                        await self._sync_doc_candidate(
                            connector_id,
                            candidate,
                            auth=auth,
                            active_by_ext=active_by_ext,
                            report=report,
                        )
                    except ConnectorHttpError as exc:
                        report.errors.append(
                            _redact_secrets(
                                f"{candidate.external_id}: {exc}", tuple(auth.secrets)
                            )
                        )
            except ConnectorHttpError as exc:
                wiki_complete = False
                report.errors.append(_redact_secrets(f"wiki: {exc}", tuple(auth.secrets)))

        # 3. Deletion Tombstones (only for enabled, complete, non-truncated listings)
        deleted_ids: list[str] = []
        if self.config.folder_token and drive_complete:
            deleted_ids.extend(
                ext_id
                for ext_id in active_by_ext
                if ext_id.startswith("feishu:doc:") and ext_id not in seen_drive_ids
            )
        if self.config.wiki_space_id and wiki_complete:
            deleted_ids.extend(
                ext_id
                for ext_id in active_by_ext
                if ext_id.startswith("feishu:wiki:") and ext_id not in seen_wiki_ids
            )

        deleted_ids.sort()
        if deleted_ids:
            try:
                tomb_resp = await self.client.tombstone(
                    connector_id,
                    deleted_ids,
                    reason="feishu_upstream_deleted",
                )
                report.tombstoned = int(
                    tomb_resp.get("tombstoned_cursors", len(deleted_ids))
                )
            except ConnectorHttpError as exc:
                report.errors.append(
                    _redact_secrets(f"tombstone: {exc}", tuple(auth.secrets))
                )

        return report

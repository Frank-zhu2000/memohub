"""Pure-HTTP GitHub incremental sync connector for MemoHub (zero core/DB imports)."""

from __future__ import annotations

import base64
import binascii
import fnmatch
import hashlib
import ipaddress
import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from memohub.connectors.http_client import (
    ConnectorHttpError,
    MemoHubConnectorClient,
)
from memohub.connectors.watch import (
    TEXT_MEDIA_TYPES,
    _normalize_uri_prefix,
    is_hard_excluded_path,
)
from memohub.exceptions import ConfigurationError, InvalidInputError
from memohub.models import ConnectorKind, Visibility, validate_credential_ref

MAX_UPSTREAM_RESPONSE_BYTES: int = 4 * 1024 * 1024
_MAX_ERROR_BODY_BYTES: int = 1024
_READ_CHUNK_BYTES: int = 65536
_MAX_PAGES: int = 50
_GITHUB_PER_PAGE: int = 100
_GITHUB_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}\Z")
_GITHUB_API_VERSION = "2022-11-28"
_USER_AGENT = "MemoHub-Connector/1.2"
_BEARER_RE = re.compile(r"(?i)\bBearer\s+\S+")
_TOKEN_AUTH_RE = re.compile(r"(?i)\btoken\s+\S+")
_SECRET_JSON_RE = re.compile(
    r'(?i)("(?:app_secret|tenant_access_token|access_token|token|client_secret)"\s*:\s*")[^"]*(")'
)
_LOCAL_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
    }
)
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
_NEXT_LINK_RE = re.compile(r'<[^>]+>\s*;\s*rel="next"')

GITHUB_DOC_MEDIA_TYPES: dict[str, str] = {
    **TEXT_MEDIA_TYPES,
    ".markdown": "text/markdown",
    ".mdx": "text/markdown",
    ".rst": "text/x-rst",
    ".adoc": "text/plain",
}


def _validate_required_credential_ref(ref: str, *, field_name: str) -> str:
    """Validate that a credential reference strictly uses 'env:<UPPER_SNAKE_VAR>' syntax."""
    if not isinstance(ref, str) or not ref.strip():
        raise ConfigurationError(
            f"{field_name} must use 'env:<ENV_VAR_NAME>' syntax (plaintext secrets are forbidden)."
        )
    try:
        validated = validate_credential_ref(ref)
    except ValueError:
        raise ConfigurationError(
            f"{field_name} must use 'env:<ENV_VAR_NAME>' syntax (plaintext secrets are forbidden)."
        ) from None
    if not validated:
        raise ConfigurationError(
            f"{field_name} must use 'env:<ENV_VAR_NAME>' syntax (plaintext secrets are forbidden)."
        )
    return validated


def _resolve_env_credential(ref: str, *, field_name: str) -> str:
    """Resolve an 'env:<VAR_NAME>' credential at runtime; fail fast with ConfigurationError."""
    validated = _validate_required_credential_ref(ref, field_name=field_name)
    var_name = validated.split(":", 1)[1]
    value = os.getenv(var_name)
    if value is None or not value.strip():
        raise ConfigurationError(
            f"Missing required environment variable {var_name!r} for {field_name} ({validated})."
        )
    return value.strip()


def _redact_secrets(text: str, secrets: Sequence[str] = ()) -> str:
    """Scrub resolved tokens/secrets and Authorization patterns from diagnostics."""
    cleaned = text
    for raw in secrets:
        if not raw:
            continue
        cleaned = cleaned.replace(raw, "[REDACTED]")
        encoded = quote(raw, safe="")
        if encoded and encoded != raw:
            cleaned = cleaned.replace(encoded, "[REDACTED]")
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _TOKEN_AUTH_RE.sub("token [REDACTED]", cleaned)
    cleaned = _SECRET_JSON_RE.sub(r"\1[REDACTED]\2", cleaned)
    return cleaned


def _is_non_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        if _is_non_public_ip(ip_obj.ipv4_mapped):
            return True
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def _looks_like_obfuscated_ip(hostname: str) -> bool:
    """Detect decimal/hex/octal/short-form IPv4 literals (e.g. 127.1, 0177.0.0.1, 2130706433)."""
    labels = hostname.split(".")
    last = labels[-1]
    if last.isdigit():
        return True
    if last.startswith(("0x", "0X")):
        try:
            int(last, 16)
            return True
        except ValueError:
            return False
    return False


def _validate_base_url_syntax(raw_url: str, *, label: str) -> str:
    """Validate http/https scheme, hostname presence, and absence of embedded userinfo."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise InvalidInputError(f"{label} api_base_url must not be empty.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise InvalidInputError(f"{label} api_base_url contains illegal whitespace/control chars.")
    parts = urlsplit(cleaned)
    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise InvalidInputError(
            f"{label} api_base_url must use 'http' or 'https' scheme (got {scheme!r})."
        )
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise InvalidInputError(
            f"{label} api_base_url must not contain embedded userinfo credentials."
        )
    if parts.query or parts.fragment:
        raise InvalidInputError(f"{label} api_base_url must not contain query or fragment.")
    hostname = (parts.hostname or "").strip()
    if not hostname:
        raise InvalidInputError(f"{label} api_base_url is missing a hostname.")
    if "%" in hostname:
        raise InvalidInputError(f"{label} api_base_url hostname must not contain zone IDs.")
    try:
        port = parts.port
    except ValueError:
        raise InvalidInputError(f"{label} api_base_url contains an invalid port.") from None
    if port is not None and not (1 <= port <= 65535):
        raise InvalidInputError(f"{label} api_base_url port must be between 1 and 65535.")
    return cleaned.rstrip("/")


def _validate_upstream_base_url(
    raw_url: str,
    *,
    allow_private_base_url: bool = False,
    has_custom_transport: bool = False,
    label: str = "Upstream",
) -> str:
    """Enforce strict SSRF guards on upstream API base URLs unless explicitly opted in."""
    cleaned = _validate_base_url_syntax(raw_url, label=label)
    if allow_private_base_url or has_custom_transport:
        return cleaned

    parts = urlsplit(cleaned)
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if (
        host in _LOCAL_HOSTNAMES
        or host.endswith(_LOCAL_SUFFIXES)
        or ("." not in host and ":" not in host)
    ):
        raise InvalidInputError(
            f"{label} api_base_url targets a disallowed internal/loopback host: {host!r}."
        )
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if _is_non_public_ip(ip_obj):
            raise InvalidInputError(
                f"{label} api_base_url targets a disallowed non-public IP address."
            )
    elif _looks_like_obfuscated_ip(host):
        raise InvalidInputError(
            f"{label} api_base_url targets a disallowed obfuscated IP literal: {host!r}."
        )
    return cleaned


def _build_upstream_client(
    *,
    timeout_s: float,
    upstream_transport: httpx.AsyncBaseTransport | None,
    allow_private_base_url: bool,
) -> httpx.AsyncClient:
    """Build an httpx.AsyncClient with redirects strictly disabled."""
    if upstream_transport is not None:
        return httpx.AsyncClient(
            transport=upstream_transport,
            timeout=timeout_s,
            follow_redirects=False,
            trust_env=False,
        )
    if allow_private_base_url:
        return httpx.AsyncClient(
            timeout=timeout_s,
            follow_redirects=False,
            trust_env=False,
        )
    try:
        return httpx.AsyncClient(timeout=timeout_s, follow_redirects=False)
    except httpx.InvalidURL:
        return httpx.AsyncClient(timeout=timeout_s, follow_redirects=False, trust_env=False)


async def _bounded_upstream_request(
    http_client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    secrets: Sequence[str] = (),
    label: str = "Upstream",
    max_bytes: int = MAX_UPSTREAM_RESPONSE_BYTES,
) -> tuple[int, httpx.Headers, bytes]:
    """Perform a non-redirecting bounded HTTP request and scrub secrets from any error."""
    safe_path = urlsplit(url).path or "/"
    try:
        async with http_client.stream(
            method,
            url,
            headers=headers,
            params=params,
            json=json_body,
        ) as resp:
            status = resp.status_code
            resp_headers = resp.headers
            if status == 304:
                return status, resp_headers, b""
            if 300 <= status < 400:
                raise ConnectorHttpError(
                    _redact_secrets(
                        f"{label} unexpected redirect HTTP {status} calling {method} {safe_path}",
                        secrets,
                    ),
                    status_code=status,
                )
            if resp.is_error:
                err_buf = bytearray()
                async for chunk in resp.aiter_bytes(_MAX_ERROR_BODY_BYTES):
                    remaining = _MAX_ERROR_BODY_BYTES - len(err_buf)
                    if remaining <= 0:
                        break
                    err_buf.extend(chunk[:remaining])
                snippet = bytes(err_buf).decode("utf-8", errors="replace")[:300]
                raise ConnectorHttpError(
                    _redact_secrets(
                        f"{label} HTTP {status} calling {method} {safe_path}: {snippet}",
                        secrets,
                    ),
                    status_code=status,
                )

            content_len = resp_headers.get("content-length")
            if content_len and content_len.isdigit() and int(content_len) > max_bytes:
                raise ConnectorHttpError(
                    f"{label} response from {method} {safe_path} exceeds maximum size "
                    f"({max_bytes} bytes).",
                    status_code=status,
                )

            buf = bytearray()
            async for chunk in resp.aiter_bytes(_READ_CHUNK_BYTES):
                if len(buf) + len(chunk) > max_bytes:
                    raise ConnectorHttpError(
                        f"{label} response from {method} {safe_path} exceeds maximum size "
                        f"({max_bytes} bytes).",
                        status_code=status,
                    )
                buf.extend(chunk)
            return status, resp_headers, bytes(buf)
    except ConnectorHttpError:
        raise
    except httpx.HTTPError as exc:
        raise ConnectorHttpError(
            _redact_secrets(
                f"{label} transport error ({type(exc).__name__}) calling {method} {safe_path}",
                secrets,
            )
        ) from None


def _parse_json_bytes(
    raw: bytes,
    *,
    status_code: int,
    label: str,
    context: str,
    secrets: Sequence[str] = (),
) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ConnectorHttpError(
            _redact_secrets(
                f"{label} returned invalid JSON ({status_code}) for {context}",
                secrets,
            ),
            status_code=status_code,
        ) from None


def _encode_rel_path(rel_path: str) -> str:
    return "/".join(quote(seg, safe="") for seg in PurePosixPath(rel_path).parts)


def _matches_doc_paths(rel_path: str, doc_paths: tuple[str, ...]) -> bool:
    """Return True if a GitHub tree path matches doc_paths and passes secret/type exclusions."""
    cleaned = rel_path.strip().lstrip("/")
    if not cleaned or len(f"github:doc:{cleaned}") > 512:
        return False
    parts = PurePosixPath(cleaned).parts
    if not parts or any(seg in {"", ".", ".."} for seg in parts):
        return False
    if is_hard_excluded_path(cleaned):
        return False
    ext = PurePosixPath(cleaned).suffix.lower()
    if ext not in GITHUB_DOC_MEDIA_TYPES:
        return False
    if not doc_paths:
        return False
    for pattern in doc_paths:
        pat = pattern.strip().lstrip("/")
        if not pat:
            continue
        if pat.endswith("/"):
            if cleaned.startswith(pat):
                return True
        elif any(ch in pat for ch in "*?["):
            if fnmatch.fnmatch(cleaned, pat):
                return True
        elif cleaned == pat or cleaned.startswith(f"{pat}/"):
            return True
    return False


def _parse_iso_dt(raw: Any) -> datetime | str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    normalized = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return cleaned


def _extract_label_names(item: dict[str, Any]) -> list[str]:
    raw_labels = item.get("labels")
    if not isinstance(raw_labels, list):
        return []
    names: list[str] = []
    for entry in raw_labels:
        if isinstance(entry, dict) and entry.get("name"):
            names.append(str(entry["name"]).strip())
        elif isinstance(entry, str) and entry.strip():
            names.append(entry.strip())
    return names


def _render_issue_markdown(owner: str, repo_name: str, item: dict[str, Any]) -> str:
    number = item.get("number")
    title = str(item.get("title") or "").strip() or f"Issue #{number}"
    state = str(item.get("state") or "unknown").strip()
    user_obj = item.get("user")
    author = (
        str(user_obj.get("login") or "").strip()
        if isinstance(user_obj, dict)
        else ""
    ) or "unknown"
    labels = _extract_label_names(item)
    html_url = str(item.get("html_url") or "").strip()
    updated_at = str(item.get("updated_at") or item.get("created_at") or "").strip()
    body = str(item.get("body") or "").strip()

    lines = [
        f"# Issue #{number}: {title}",
        "",
        f"- **Repository**: `{owner}/{repo_name}`",
        f"- **State**: {state}",
        f"- **Author**: {author}",
    ]
    if labels:
        lines.append(f"- **Labels**: {', '.join(labels)}")
    if html_url:
        lines.append(f"- **URL**: {html_url}")
    if updated_at:
        lines.append(f"- **Updated**: {updated_at}")
    if body:
        lines.extend(["", body])
    lines.append("")
    return "\n".join(lines)


def _render_pr_markdown(owner: str, repo_name: str, item: dict[str, Any]) -> str:
    number = item.get("number")
    title = str(item.get("title") or "").strip() or f"PR #{number}"
    state = str(item.get("state") or "unknown").strip()
    merged_at = str(item.get("merged_at") or "").strip()
    is_draft = bool(item.get("draft", False))
    state_label = f"{state} (merged)" if merged_at else (f"{state} (draft)" if is_draft else state)
    user_obj = item.get("user")
    author = (
        str(user_obj.get("login") or "").strip()
        if isinstance(user_obj, dict)
        else ""
    ) or "unknown"
    head_obj = item.get("head")
    base_obj = item.get("base")
    head_ref = str(head_obj.get("ref") or "").strip() if isinstance(head_obj, dict) else ""
    base_ref = str(base_obj.get("ref") or "").strip() if isinstance(base_obj, dict) else ""
    labels = _extract_label_names(item)
    html_url = str(item.get("html_url") or "").strip()
    updated_at = str(item.get("updated_at") or item.get("created_at") or "").strip()
    body = str(item.get("body") or "").strip()

    lines = [
        f"# PR #{number}: {title}",
        "",
        f"- **Repository**: `{owner}/{repo_name}`",
        f"- **State**: {state_label}",
        f"- **Author**: {author}",
    ]
    if head_ref or base_ref:
        lines.append(f"- **Branch**: `{head_ref or '?'}` -> `{base_ref or '?'}`")
    if labels:
        lines.append(f"- **Labels**: {', '.join(labels)}")
    if html_url:
        lines.append(f"- **URL**: {html_url}")
    if updated_at:
        lines.append(f"- **Updated**: {updated_at}")
    if body:
        lines.extend(["", body])
    lines.append("")
    return "\n".join(lines)


@dataclass(slots=True)
class GitHubSyncConfig:
    """Configuration for the pure-HTTP GitHub incremental sync connector."""

    owner: str
    repo_name: str
    space_id: str
    connector_name: str = ""
    visibility: Visibility = Visibility.PRIVATE
    credential_ref: str = "env:GITHUB_TOKEN"
    api_base_url: str = "https://api.github.com"
    include_issues: bool = True
    include_prs: bool = True
    include_docs: bool = True
    doc_paths: tuple[str, ...] = ("docs/", "README.md", "README_EN.md")
    branch: str = "main"
    max_items: int = 200
    tags: tuple[str, ...] = ()
    allow_private_base_url: bool = False
    subject_id: str | None = None
    uri_prefix: str = ""

    def __post_init__(self) -> None:
        self.owner = self.owner.strip()
        self.repo_name = self.repo_name.strip()
        self.space_id = self.space_id.strip()
        self.branch = self.branch.strip() or "main"
        if not _GITHUB_SLUG_RE.fullmatch(self.owner):
            raise InvalidInputError(f"Invalid GitHub owner: {self.owner!r}")
        if not _GITHUB_SLUG_RE.fullmatch(self.repo_name):
            raise InvalidInputError(f"Invalid GitHub repo_name: {self.repo_name!r}")
        if not self.space_id:
            raise InvalidInputError("space_id must not be empty.")
        if (
            ".." in self.branch
            or self.branch.startswith("/")
            or any(ch.isspace() or ord(ch) < 32 for ch in self.branch)
        ):
            raise InvalidInputError(f"Invalid GitHub branch: {self.branch!r}")
        if self.max_items <= 0:
            raise ValueError("max_items must be positive")
        self.credential_ref = _validate_required_credential_ref(
            self.credential_ref, field_name="credential_ref"
        )
        self.api_base_url = _validate_base_url_syntax(self.api_base_url, label="GitHub")
        self.doc_paths = tuple(
            str(p).strip().lstrip("/") for p in self.doc_paths if str(p).strip()
        )
        self.tags = tuple(str(t).strip() for t in self.tags if str(t).strip())
        default_prefix = f"mem://connectors/github/{self.owner}/{self.repo_name}"
        self.uri_prefix = _normalize_uri_prefix(self.uri_prefix, default_prefix)


@dataclass(slots=True)
class GitHubSyncReport:
    """Summary returned by a single `GitHubSyncConnector.sync_once()` cycle."""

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


class GitHubSyncConnector:
    """Pure-HTTP GitHub Issues, PRs, and Docs incremental sync connector."""

    def __init__(
        self,
        client: MemoHubConnectorClient,
        config: GitHubSyncConfig,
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
            label="GitHub",
        )
        self._upstream = _build_upstream_client(
            timeout_s=timeout_s,
            upstream_transport=upstream_transport,
            allow_private_base_url=self.config.allow_private_base_url,
        )
        self._connector_id: str | None = None

    async def aclose(self) -> None:
        await self._upstream.aclose()

    async def __aenter__(self) -> GitHubSyncConnector:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    def _effective_connector_name(self) -> str:
        raw = (
            self.config.connector_name.strip()
            or f"github:{self.config.owner}/{self.config.repo_name}"
        )
        return raw[:128]

    def _github_headers(self, token: str, *, etag: str | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": _GITHUB_API_VERSION,
            "User-Agent": _USER_AGENT,
        }
        if etag:
            headers["If-None-Match"] = etag
        return headers

    async def _ensure_connector(self) -> str:
        if self._connector_id is not None:
            return self._connector_id
        rec = await self.client.ensure_connector(
            self.config.space_id,
            kind=ConnectorKind.GITHUB,
            name=self._effective_connector_name(),
            subject_id=self.config.subject_id,
            visibility=self.config.visibility,
            uri_path=f"{self.config.uri_prefix}/",
            credential_ref=self.config.credential_ref,
            config={
                "owner": self.config.owner,
                "repo_name": self.config.repo_name,
                "branch": self.config.branch,
                "doc_paths": list(self.config.doc_paths),
                "api_base_url": self.config.api_base_url,
                "include_issues": self.config.include_issues,
                "include_prs": self.config.include_prs,
                "include_docs": self.config.include_docs,
                "max_items": self.config.max_items,
            },
        )
        self._connector_id = str(rec["id"])
        return self._connector_id

    async def _fetch_paginated_list(
        self,
        path: str,
        *,
        token: str,
        remaining_budget: int,
        skip_pull_requests: bool = False,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Fetch paginated GitHub REST list endpoint; returns (items, listing_complete)."""
        items: list[dict[str, Any]] = []
        complete = True
        page = 1
        while page <= _MAX_PAGES:
            url = f"{self.config.api_base_url}{path}"
            status, headers, raw = await _bounded_upstream_request(
                self._upstream,
                "GET",
                url,
                headers=self._github_headers(token),
                params={"state": "all", "per_page": _GITHUB_PER_PAGE, "page": page},
                secrets=(token,),
                label="GitHub",
                max_bytes=self._max_response_bytes,
            )
            payload = _parse_json_bytes(
                raw,
                status_code=status,
                label="GitHub",
                context=path,
                secrets=(token,),
            )
            if not isinstance(payload, list):
                raise ConnectorHttpError(
                    f"GitHub returned unexpected non-list JSON for {path}",
                    status_code=status,
                )
            if not payload:
                break

            has_more_pages = bool(_NEXT_LINK_RE.search(headers.get("link") or "")) or (
                len(payload) >= _GITHUB_PER_PAGE
            )
            for idx, entry in enumerate(payload):
                if not isinstance(entry, dict):
                    continue
                if skip_pull_requests and "pull_request" in entry:
                    continue
                if len(items) >= remaining_budget:
                    # Check whether there are remaining eligible items or further pages.
                    if has_more_pages or idx < len(payload):
                        complete = False
                    return items, complete
                items.append(entry)

            if not has_more_pages:
                break
            page += 1
            if page > _MAX_PAGES:
                complete = False

        return items, complete

    async def _sync_issue_or_pr(
        self,
        connector_id: str,
        item: dict[str, Any],
        *,
        is_pr: bool,
        active_by_ext: dict[str, dict[str, Any]],
        report: GitHubSyncReport,
    ) -> None:
        number = item.get("number")
        if number is None:
            return
        kind_tag = "pr" if is_pr else "issue"
        ext_id = f"github:{kind_tag}:{number}"
        markdown = (
            _render_pr_markdown(self.config.owner, self.config.repo_name, item)
            if is_pr
            else _render_issue_markdown(self.config.owner, self.config.repo_name, item)
        )
        content_sha256 = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
        existing = active_by_ext.get(ext_id)
        if existing is not None and existing.get("content_sha256") == content_sha256:
            report.skipped += 1
            return

        title_raw = str(item.get("title") or "").strip()
        title = (
            f"PR #{number}: {title_raw}" if is_pr else f"#{number}: {title_raw}"
        )[:200]
        subdir = "prs" if is_pr else "issues"
        uri_hint = f"{self.config.uri_prefix}/{subdir}/{number}.md"[:512]
        remote_updated = str(item.get("updated_at") or item.get("created_at") or "").strip()
        etag = str(item.get("etag") or remote_updated or "")[:256]
        tags = (*self.config.tags, "github", kind_tag)
        retain_resp = await self.client.retain_resource(
            self.config.space_id,
            content=markdown,
            subject_id=self.config.subject_id,
            visibility=self.config.visibility,
            title=title,
            uri_hint=uri_hint,
            tags=tags,
            media_type="text/markdown",
            external_ref=f"github:{self.config.owner}/{self.config.repo_name}:{kind_tag}:{number}",
            occurred_at=_parse_iso_dt(remote_updated),
            metadata={
                "connector_id": connector_id,
                "connector_kind": ConnectorKind.GITHUB.value,
                "item_type": kind_tag,
                "owner": self.config.owner,
                "repo_name": self.config.repo_name,
                "number": number,
                "state": str(item.get("state") or ""),
                "html_url": str(item.get("html_url") or ""),
                "remote_updated_at": remote_updated,
                "content_sha256": content_sha256,
            },
        )
        await self.client.upsert_cursor(
            connector_id,
            external_id=ext_id,
            external_etag=etag,
            content_sha256=content_sha256,
            resource_id=retain_resp.get("resource_id"),
            source_id=retain_resp.get("source_id"),
            uri_path=uri_hint,
            metadata={
                "connector_kind": ConnectorKind.GITHUB.value,
                "item_type": kind_tag,
                "remote_updated_at": remote_updated,
                "html_url": str(item.get("html_url") or ""),
            },
        )
        if existing is not None:
            report.updated += 1
        else:
            report.ingested += 1

    async def _sync_doc_entry(
        self,
        connector_id: str,
        rel_path: str,
        blob_sha: str,
        *,
        token: str,
        active_by_ext: dict[str, dict[str, Any]],
        report: GitHubSyncReport,
    ) -> None:
        ext_id = f"github:doc:{rel_path}"
        existing = active_by_ext.get(ext_id)
        prior_etag = str(existing.get("external_etag") or "").strip() if existing else ""
        encoded_path = _encode_rel_path(rel_path)
        path = (
            f"/repos/{quote(self.config.owner, safe='')}/"
            f"{quote(self.config.repo_name, safe='')}/contents/{encoded_path}"
        )
        url = f"{self.config.api_base_url}{path}"
        status, resp_headers, raw = await _bounded_upstream_request(
            self._upstream,
            "GET",
            url,
            headers=self._github_headers(token, etag=prior_etag or None),
            params={"ref": self.config.branch},
            secrets=(token,),
            label="GitHub",
            max_bytes=self._max_response_bytes,
        )
        if status == 304:
            report.skipped += 1
            return

        payload = _parse_json_bytes(
            raw,
            status_code=status,
            label="GitHub",
            context=path,
            secrets=(token,),
        )
        if not isinstance(payload, dict):
            raise ConnectorHttpError(
                f"GitHub returned unexpected non-object JSON for {rel_path}",
                status_code=status,
            )

        raw_content = payload.get("content")
        encoding = str(payload.get("encoding") or "").strip().lower()
        if not isinstance(raw_content, str):
            return
        if encoding == "base64":
            try:
                decoded_bytes = base64.b64decode(raw_content, validate=False)
            except (binascii.Error, ValueError):
                return
            if len(decoded_bytes) > self._max_response_bytes or b"\x00" in decoded_bytes:
                return
            try:
                text = decoded_bytes.decode("utf-8")
            except UnicodeDecodeError:
                return
        else:
            text = raw_content
        if not text.strip():
            return

        content_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if existing is not None and existing.get("content_sha256") == content_sha256:
            report.skipped += 1
            return

        resp_etag = (
            (resp_headers.get("etag") or "").strip()
            or str(payload.get("sha") or blob_sha or "").strip()
        )[:256]
        ext = PurePosixPath(rel_path).suffix.lower()
        media_type = GITHUB_DOC_MEDIA_TYPES.get(ext, "text/markdown")
        uri_hint = f"{self.config.uri_prefix}/docs/{rel_path}"[:512]
        tags = (*self.config.tags, "github", "doc")

        retain_resp = await self.client.retain_resource(
            self.config.space_id,
            content=text,
            subject_id=self.config.subject_id,
            visibility=self.config.visibility,
            title=rel_path[:200],
            uri_hint=uri_hint,
            tags=tags,
            media_type=media_type,
            external_ref=f"github:{self.config.owner}/{self.config.repo_name}:doc:{rel_path}",
            metadata={
                "connector_id": connector_id,
                "connector_kind": ConnectorKind.GITHUB.value,
                "item_type": "doc",
                "owner": self.config.owner,
                "repo_name": self.config.repo_name,
                "branch": self.config.branch,
                "relative_path": rel_path,
                "blob_sha": str(payload.get("sha") or blob_sha or ""),
                "html_url": str(payload.get("html_url") or ""),
                "content_sha256": content_sha256,
            },
        )
        await self.client.upsert_cursor(
            connector_id,
            external_id=ext_id,
            external_etag=resp_etag,
            content_sha256=content_sha256,
            resource_id=retain_resp.get("resource_id"),
            source_id=retain_resp.get("source_id"),
            uri_path=uri_hint,
            metadata={
                "connector_kind": ConnectorKind.GITHUB.value,
                "item_type": "doc",
                "relative_path": rel_path,
                "blob_sha": str(payload.get("sha") or blob_sha or ""),
            },
        )
        if existing is not None:
            report.updated += 1
        else:
            report.ingested += 1

    async def sync_once(self) -> GitHubSyncReport:
        """Run one incremental GitHub sync cycle with SHA-256/ETag skip & deletion tombstones."""
        _validate_upstream_base_url(
            self.config.api_base_url,
            allow_private_base_url=self.config.allow_private_base_url,
            has_custom_transport=self._has_custom_transport,
            label="GitHub",
        )
        token = _resolve_env_credential(
            self.config.credential_ref, field_name="credential_ref"
        )

        connector_id = await self._ensure_connector()
        report = GitHubSyncReport(connector_id=connector_id)

        active_cursors = await self.client.list_active_cursors(connector_id)
        active_by_ext: dict[str, dict[str, Any]] = {
            str(cur["external_id"]): cur
            for cur in active_cursors
            if cur.get("external_id")
        }

        remaining_budget = self.config.max_items
        owner_seg = quote(self.config.owner, safe="")
        repo_seg = quote(self.config.repo_name, safe="")

        seen_issue_ids: set[str] = set()
        seen_pr_ids: set[str] = set()
        seen_doc_ids: set[str] = set()
        issues_complete = False
        prs_complete = False
        docs_complete = False

        # 1. Issues
        if self.config.include_issues and remaining_budget > 0:
            try:
                issues, issues_complete = await self._fetch_paginated_list(
                    f"/repos/{owner_seg}/{repo_seg}/issues",
                    token=token,
                    remaining_budget=remaining_budget,
                    skip_pull_requests=True,
                )
                remaining_budget = max(0, remaining_budget - len(issues))
                for issue in issues:
                    number = issue.get("number")
                    if number is None:
                        continue
                    ext_id = f"github:issue:{number}"
                    seen_issue_ids.add(ext_id)
                    try:
                        await self._sync_issue_or_pr(
                            connector_id,
                            issue,
                            is_pr=False,
                            active_by_ext=active_by_ext,
                            report=report,
                        )
                    except ConnectorHttpError as exc:
                        report.errors.append(
                            _redact_secrets(f"{ext_id}: {exc}", (token,))
                        )
            except ConnectorHttpError as exc:
                issues_complete = False
                report.errors.append(_redact_secrets(f"issues: {exc}", (token,)))

        # 2. Pull Requests
        if self.config.include_prs and remaining_budget > 0:
            try:
                prs, prs_complete = await self._fetch_paginated_list(
                    f"/repos/{owner_seg}/{repo_seg}/pulls",
                    token=token,
                    remaining_budget=remaining_budget,
                    skip_pull_requests=False,
                )
                remaining_budget = max(0, remaining_budget - len(prs))
                for pr in prs:
                    number = pr.get("number")
                    if number is None:
                        continue
                    ext_id = f"github:pr:{number}"
                    seen_pr_ids.add(ext_id)
                    try:
                        await self._sync_issue_or_pr(
                            connector_id,
                            pr,
                            is_pr=True,
                            active_by_ext=active_by_ext,
                            report=report,
                        )
                    except ConnectorHttpError as exc:
                        report.errors.append(
                            _redact_secrets(f"{ext_id}: {exc}", (token,))
                        )
            except ConnectorHttpError as exc:
                prs_complete = False
                report.errors.append(_redact_secrets(f"prs: {exc}", (token,)))

        # 3. Repository Docs
        if self.config.include_docs and remaining_budget > 0:
            branch_seg = quote(self.config.branch, safe="")
            tree_path = f"/repos/{owner_seg}/{repo_seg}/git/trees/{branch_seg}"
            try:
                status, _headers, raw = await _bounded_upstream_request(
                    self._upstream,
                    "GET",
                    f"{self.config.api_base_url}{tree_path}",
                    headers=self._github_headers(token),
                    params={"recursive": "1"},
                    secrets=(token,),
                    label="GitHub",
                    max_bytes=self._max_response_bytes,
                )
                tree_payload = _parse_json_bytes(
                    raw,
                    status_code=status,
                    label="GitHub",
                    context=tree_path,
                    secrets=(token,),
                )
                if not isinstance(tree_payload, dict) or not isinstance(
                    tree_payload.get("tree"), list
                ):
                    raise ConnectorHttpError(
                        "GitHub git tree response missing 'tree' list",
                        status_code=status,
                    )
                tree_truncated = bool(tree_payload.get("truncated", False))
                docs_complete = not tree_truncated
                eligible_entries: list[tuple[str, str]] = []
                for entry in tree_payload["tree"]:
                    if not isinstance(entry, dict) or entry.get("type") != "blob":
                        continue
                    rel_path = str(entry.get("path") or "").strip().lstrip("/")
                    if not _matches_doc_paths(rel_path, self.config.doc_paths):
                        continue
                    size_val = entry.get("size")
                    if isinstance(size_val, int) and (
                        size_val == 0 or size_val > self._max_response_bytes
                    ):
                        continue
                    eligible_entries.append((rel_path, str(entry.get("sha") or "")))

                eligible_entries.sort(key=lambda pair: pair[0])
                if len(eligible_entries) > remaining_budget:
                    eligible_entries = eligible_entries[:remaining_budget]
                    docs_complete = False

                for rel_path, blob_sha in eligible_entries:
                    ext_id = f"github:doc:{rel_path}"
                    seen_doc_ids.add(ext_id)
                    try:
                        await self._sync_doc_entry(
                            connector_id,
                            rel_path,
                            blob_sha,
                            token=token,
                            active_by_ext=active_by_ext,
                            report=report,
                        )
                    except ConnectorHttpError as exc:
                        report.errors.append(
                            _redact_secrets(f"{ext_id}: {exc}", (token,))
                        )
            except ConnectorHttpError as exc:
                docs_complete = False
                report.errors.append(_redact_secrets(f"docs: {exc}", (token,)))

        # 4. Deletion Tombstones (strictly for enabled, complete, non-truncated categories)
        deleted_ids: list[str] = []
        if self.config.include_issues and issues_complete:
            deleted_ids.extend(
                ext_id
                for ext_id in active_by_ext
                if ext_id.startswith("github:issue:") and ext_id not in seen_issue_ids
            )
        if self.config.include_prs and prs_complete:
            deleted_ids.extend(
                ext_id
                for ext_id in active_by_ext
                if ext_id.startswith("github:pr:") and ext_id not in seen_pr_ids
            )
        if self.config.include_docs and docs_complete:
            deleted_ids.extend(
                ext_id
                for ext_id in active_by_ext
                if ext_id.startswith("github:doc:") and ext_id not in seen_doc_ids
            )

        deleted_ids.sort()
        if deleted_ids:
            try:
                tomb_resp = await self.client.tombstone(
                    connector_id,
                    deleted_ids,
                    reason="github_upstream_deleted",
                )
                report.tombstoned = int(
                    tomb_resp.get("tombstoned_cursors", len(deleted_ids))
                )
            except ConnectorHttpError as exc:
                report.errors.append(_redact_secrets(f"tombstone: {exc}", (token,)))

        return report

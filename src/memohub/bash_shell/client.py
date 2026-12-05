"""Pure HTTP client for MemoHub cross-platform virtual-FS thin shell (zero core/DB imports)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class BashShellError(RuntimeError):
    """Actionable error surfaced by memohub-bash commands (with secrets redacted)."""


def _encode_seg(val: str) -> str:
    return quote(val, safe="")


def _redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


@dataclass(slots=True)
class BashShellConfig:
    """HTTP connection & identity headers for the pure-HTTP memohub-bash thin shell."""

    base_url: str = "http://127.0.0.1:8765"
    api_key: str = ""
    tenant_id: str = "local"
    space_id: str = "personal:owner"
    user_id: str = "owner"
    agent_id: str = "memohub-bash"
    roles: str = ""
    timeout_s: float = 15.0

    def __post_init__(self) -> None:
        self.base_url = self.base_url.rstrip("/")

    @classmethod
    def from_env(cls) -> BashShellConfig:
        raw_timeout = (os.getenv("MEMOHUB_BASH_TIMEOUT_S") or "").strip()
        return cls(
            base_url=(os.getenv("MEMOHUB_URL") or "http://127.0.0.1:8765").rstrip("/"),
            api_key=os.getenv("MEMOHUB_API_KEY", ""),
            tenant_id=os.getenv("MEMOHUB_TENANT_ID") or "local",
            space_id=os.getenv("MEMOHUB_SPACE_ID") or "personal:owner",
            user_id=os.getenv("MEMOHUB_USER_ID") or "owner",
            agent_id=os.getenv("MEMOHUB_AGENT_ID") or "memohub-bash",
            roles=os.getenv("MEMOHUB_ROLES") or "",
            timeout_s=float(raw_timeout) if raw_timeout else 15.0,
        )


def _build_sync_client(
    base_url: str, timeout_s: float, transport: httpx.BaseTransport | None
) -> httpx.Client:
    if transport is not None:
        return httpx.Client(transport=transport, timeout=timeout_s, trust_env=False)
    host = (urlsplit(base_url).hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        return httpx.Client(timeout=timeout_s, trust_env=False)
    try:
        return httpx.Client(timeout=timeout_s)
    except httpx.InvalidURL:
        return httpx.Client(timeout=timeout_s, trust_env=False)


class MemoHubHttpClient:
    """Thin synchronous HTTP client calling MemoHub REST /v1/* endpoints only."""

    def __init__(
        self,
        config: BashShellConfig | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.config = config or BashShellConfig.from_env()
        self._client = _build_sync_client(self.config.base_url, self.config.timeout_s, transport)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> MemoHubHttpClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _headers(self) -> dict[str, str]:
        headers = {
            "X-Tenant-Id": self.config.tenant_id,
            "X-User-Id": self.config.user_id,
            "X-Agent-Id": self.config.agent_id,
        }
        if self.config.roles.strip():
            headers["X-Roles"] = self.config.roles.strip()
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.config.base_url}{path}"
        try:
            resp = self._client.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
            )
        except httpx.HTTPError as exc:
            raise BashShellError(
                _redact_secret(
                    f"Transport error ({type(exc).__name__}) calling {path}",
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
            raise BashShellError(
                _redact_secret(f"HTTP {resp.status_code}: {detail}", self.config.api_key)
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise BashShellError(f"Invalid JSON response ({resp.status_code}) from {path}") from exc
        return payload if isinstance(payload, dict) else {"result": payload}

    def uri_ls(
        self,
        uri: str = "mem://",
        *,
        space_id: str | None = None,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"space_id": space_id or self.config.space_id, "uri": uri}
        if as_of:
            params["as_of"] = as_of
        return self._request_json("GET", "/v1/uri/ls", params=params)

    def uri_read(
        self,
        uri: str = "mem://",
        *,
        tier: str = "L2",
        space_id: str | None = None,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "space_id": space_id or self.config.space_id,
            "uri": uri,
            "tier": tier,
        }
        if as_of:
            params["as_of"] = as_of
        return self._request_json("GET", "/v1/uri/read", params=params)

    def uri_grep(
        self,
        pattern: str,
        *,
        uri_prefix: str = "mem://",
        space_id: str | None = None,
        regex: bool = False,
        case_sensitive: bool = False,
        as_of: str | None = None,
        include_kinds: list[str] | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "space_id": space_id or self.config.space_id,
            "pattern": pattern,
            "uri_prefix": uri_prefix,
            "regex": regex,
            "case_sensitive": case_sensitive,
            "limit": limit,
        }
        if as_of:
            body["as_of"] = as_of
        if include_kinds is not None:
            body["include_kinds"] = include_kinds
        return self._request_json("POST", "/v1/uri/grep", json_body=body)

    def recall(
        self,
        query: str,
        *,
        space_id: str | None = None,
        uri_prefix: str | None = None,
        search_mode: str = "hybrid",
        top_k: int = 10,
        tags: list[str] | None = None,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        target_space = space_id or self.config.space_id
        body: dict[str, Any] = {
            "query": query,
            "search_mode": search_mode,
            "top_k": top_k,
            "include_profile": False,
            "include_slots": False,
        }
        if uri_prefix and uri_prefix != "mem://":
            body["uri_prefix"] = uri_prefix
        if as_of:
            body["as_of"] = as_of
        if tags:
            body["filters"] = {"tags": tags}
        path = f"/v1/spaces/{_encode_seg(target_space)}/recall"
        return self._request_json("POST", path, json_body=body)

    def profile(
        self,
        *,
        space_id: str | None = None,
        subject_id: str | None = None,
    ) -> dict[str, Any]:
        target_space = space_id or self.config.space_id
        target_subject = subject_id or self.config.user_id
        path = (
            f"/v1/spaces/{_encode_seg(target_space)}"
            f"/profile/{_encode_seg(target_subject)}"
        )
        return self._request_json("GET", path)

    def list_tags(
        self,
        *,
        space_id: str | None = None,
        prefix: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        target_space = space_id or self.config.space_id
        params: dict[str, Any] = {"limit": limit}
        if prefix:
            params["prefix"] = prefix
        path = f"/v1/spaces/{_encode_seg(target_space)}/tags"
        return self._request_json("GET", path, params=params)

"""Configuration and SSRF upstream validation for the MemoHub LLM Proxy thin shell."""

from __future__ import annotations

import math
import os
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import SplitResult, urlsplit

from memohub.exceptions import ConfigurationError

_ALLOWED_SCHEMES = frozenset({"http", "https"})


def parse_allowed_hosts(raw: str | Iterable[str] | None) -> tuple[str, ...]:
    """Normalize comma-separated or iterable upstream hostnames into a unique lowercase tuple."""
    if raw is None:
        return ()
    items = raw.split(",") if isinstance(raw, str) else raw
    seen: set[str] = set()
    normalized: list[str] = []
    for item in items:
        host = str(item).strip().lower()
        if host and host not in seen:
            seen.add(host)
            normalized.append(host)
    return tuple(normalized)


def _env_first(*names: str, default: str) -> str:
    for name in names:
        val = os.getenv(name)
        if val is not None and val.strip():
            return val.strip()
    return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer") from exc


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a number") from exc


def _validate_http_url(
    url: str,
    field_name: str,
    *,
    forbid_userinfo: bool,
) -> SplitResult:
    cleaned = url.strip()
    if not cleaned:
        raise ConfigurationError(f"{field_name} must be a non-empty http/https URL")
    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        raise ConfigurationError(f"{field_name} is not a valid URL") from exc

    if parts.scheme.lower() not in _ALLOWED_SCHEMES:
        raise ConfigurationError(
            f"{field_name} must use http or https scheme (got {parts.scheme!r})"
        )
    if forbid_userinfo and (
        parts.username is not None or parts.password is not None or "@" in parts.netloc
    ):
        raise ConfigurationError(f"{field_name} must not contain embedded userinfo credentials")
    if not parts.hostname:
        raise ConfigurationError(f"{field_name} must include a valid hostname")
    try:
        _ = parts.port
    except ValueError as exc:
        raise ConfigurationError(f"{field_name} contains an invalid port") from exc
    return parts


@dataclass(slots=True)
class ProxyConfig:
    """Runtime configuration for the zero-code OpenAI/Anthropic LLM Proxy."""

    host: str = "127.0.0.1"
    port: int = 8767
    memohub_url: str = "http://127.0.0.1:8765"
    memohub_api_key: str = ""
    tenant_id: str = "local"
    space_id: str = "personal:owner"
    user_id: str = "owner"
    agent_id: str = "llm-proxy"
    openai_upstream: str = "https://api.openai.com/v1"
    anthropic_upstream: str = "https://api.anthropic.com"
    allowed_upstream_hosts: tuple[str, ...] = ()
    recall_timeout_ms: int = 200
    recall_budget_tokens: int = 1024
    recall_top_k: int = 5
    retain_timeout_ms: int = 1500
    retain_max_chars: int = 4000
    upstream_timeout_s: float = 120.0
    min_query_len: int = 2
    debug: bool = False

    def __post_init__(self) -> None:
        self.host = self.host.strip() or "127.0.0.1"
        self.memohub_url = self.memohub_url.strip().rstrip("/")
        self.openai_upstream = self.openai_upstream.strip().rstrip("/")
        self.anthropic_upstream = self.anthropic_upstream.strip().rstrip("/")
        self.tenant_id = self.tenant_id.strip() or "local"
        self.space_id = self.space_id.strip() or "personal:owner"
        self.user_id = self.user_id.strip() or "owner"
        self.agent_id = self.agent_id.strip() or "llm-proxy"
        self.allowed_upstream_hosts = parse_allowed_hosts(self.allowed_upstream_hosts)

    @classmethod
    def from_env(cls) -> ProxyConfig:
        """Build ProxyConfig from MEMOHUB_PROXY_* env vars with MEMOHUB_* fallbacks."""
        raw_api_key = os.getenv("MEMOHUB_PROXY_API_KEY")
        if raw_api_key is None or not raw_api_key.strip():
            raw_api_key = os.getenv("MEMOHUB_API_KEY", "")

        return cls(
            host=_env_first("MEMOHUB_PROXY_HOST", default="127.0.0.1"),
            port=_env_int("MEMOHUB_PROXY_PORT", 8767),
            memohub_url=_env_first(
                "MEMOHUB_PROXY_MEMOHUB_URL",
                "MEMOHUB_URL",
                default="http://127.0.0.1:8765",
            ),
            memohub_api_key=raw_api_key,
            tenant_id=_env_first(
                "MEMOHUB_PROXY_TENANT_ID",
                "MEMOHUB_TENANT_ID",
                default="local",
            ),
            space_id=_env_first(
                "MEMOHUB_PROXY_SPACE_ID",
                "MEMOHUB_SPACE_ID",
                default="personal:owner",
            ),
            user_id=_env_first(
                "MEMOHUB_PROXY_USER_ID",
                "MEMOHUB_USER_ID",
                default="owner",
            ),
            agent_id=_env_first("MEMOHUB_PROXY_AGENT_ID", default="llm-proxy"),
            openai_upstream=_env_first(
                "MEMOHUB_PROXY_OPENAI_UPSTREAM",
                default="https://api.openai.com/v1",
            ),
            anthropic_upstream=_env_first(
                "MEMOHUB_PROXY_ANTHROPIC_UPSTREAM",
                default="https://api.anthropic.com",
            ),
            allowed_upstream_hosts=parse_allowed_hosts(
                os.getenv("MEMOHUB_PROXY_ALLOWED_UPSTREAM_HOSTS", "")
            ),
            recall_timeout_ms=_env_int("MEMOHUB_PROXY_RECALL_TIMEOUT_MS", 200),
            recall_budget_tokens=_env_int("MEMOHUB_PROXY_RECALL_BUDGET_TOKENS", 1024),
            recall_top_k=_env_int("MEMOHUB_PROXY_RECALL_TOP_K", 5),
            retain_timeout_ms=_env_int("MEMOHUB_PROXY_RETAIN_TIMEOUT_MS", 1500),
            retain_max_chars=_env_int("MEMOHUB_PROXY_RETAIN_MAX_CHARS", 4000),
            upstream_timeout_s=_env_float("MEMOHUB_PROXY_UPSTREAM_TIMEOUT_S", 120.0),
            min_query_len=_env_int("MEMOHUB_PROXY_MIN_QUERY_LEN", 2),
            debug=(os.getenv("MEMOHUB_PROXY_DEBUG") or "").strip() == "1",
        )

    def validate_upstreams(self) -> None:
        """Strictly validate upstream URLs, SSRF allowlist, and numeric runtime bounds."""
        self.memohub_url = self.memohub_url.strip().rstrip("/")
        self.openai_upstream = self.openai_upstream.strip().rstrip("/")
        self.anthropic_upstream = self.anthropic_upstream.strip().rstrip("/")
        self.allowed_upstream_hosts = parse_allowed_hosts(self.allowed_upstream_hosts)

        _validate_http_url(self.memohub_url, "memohub_url", forbid_userinfo=False)
        openai_parts = _validate_http_url(
            self.openai_upstream, "openai_upstream", forbid_userinfo=True
        )
        anthropic_parts = _validate_http_url(
            self.anthropic_upstream, "anthropic_upstream", forbid_userinfo=True
        )

        if self.allowed_upstream_hosts:
            allowed_set = set(self.allowed_upstream_hosts)
            openai_host = (openai_parts.hostname or "").lower()
            anthropic_host = (anthropic_parts.hostname or "").lower()
            if openai_host not in allowed_set:
                raise ConfigurationError(
                    f"openai_upstream host {openai_host!r} is not in allowed_upstream_hosts"
                )
            if anthropic_host not in allowed_set:
                raise ConfigurationError(
                    f"anthropic_upstream host {anthropic_host!r} is not in allowed_upstream_hosts"
                )

        if isinstance(self.port, bool) or not (1 <= self.port <= 65535):
            raise ConfigurationError("port must be between 1 and 65535")
        if isinstance(self.recall_timeout_ms, bool) or self.recall_timeout_ms <= 0:
            raise ConfigurationError("recall_timeout_ms must be > 0")
        if isinstance(self.recall_budget_tokens, bool) or self.recall_budget_tokens <= 0:
            raise ConfigurationError("recall_budget_tokens must be > 0")
        if isinstance(self.recall_top_k, bool) or self.recall_top_k <= 0:
            raise ConfigurationError("recall_top_k must be > 0")
        if isinstance(self.retain_timeout_ms, bool) or self.retain_timeout_ms <= 0:
            raise ConfigurationError("retain_timeout_ms must be > 0")
        if isinstance(self.retain_max_chars, bool) or self.retain_max_chars <= 0:
            raise ConfigurationError("retain_max_chars must be > 0")
        if (
            isinstance(self.upstream_timeout_s, bool)
            or not math.isfinite(self.upstream_timeout_s)
            or self.upstream_timeout_s <= 0
        ):
            raise ConfigurationError("upstream_timeout_s must be a positive finite number")
        if isinstance(self.min_query_len, bool) or self.min_query_len < 0:
            raise ConfigurationError("min_query_len must be >= 0")

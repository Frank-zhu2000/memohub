"""Pluggable hot cache and distributed lock backends (in-process default, opt-in Redis)."""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import math
import re
import time
import uuid
from abc import ABC, abstractmethod
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from pydantic import ValidationError

from memohub.config import Settings
from memohub.exceptions import ConfigurationError
from memohub.models import RequestContext, UserProfile

_ALLOWED_REDIS_SCHEMES = frozenset({"redis", "rediss", "unix"})
_QUERY_PASSWORD_RE = re.compile(r"(?i)(^|&)(password=)[^&]*")

REDIS_UNLOCK_LUA = (
    'if redis.call("get", KEYS[1]) == ARGV[1] then '
    'return redis.call("del", KEYS[1]) '
    "else return 0 end"
)

REDIS_QPS_SLIDING_WINDOW_LUA = """\
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]
local cutoff = now_ms - window_ms
redis.call("ZREMRANGEBYSCORE", key, "-inf", cutoff)
local count = redis.call("ZCARD", key)
if count >= limit then
  local oldest = redis.call("ZRANGE", key, 0, 0, "WITHSCORES")
  local retry_after_s = 1
  if oldest and #oldest >= 2 then
    local oldest_ms = tonumber(oldest[2])
    local wait_ms = (oldest_ms + window_ms) - now_ms
    if wait_ms > 0 then
      retry_after_s = math.ceil(wait_ms / 1000.0)
    end
    if retry_after_s < 1 then
      retry_after_s = 1
    end
  end
  return {0, count, retry_after_s}
end
redis.call("ZADD", key, now_ms, member)
redis.call("PEXPIRE", key, math.max(1000, window_ms * 2))
return {1, count + 1, 0}
"""


def _encode_key_part(value: str) -> str:
    """Percent-encode key segments so wildcards (*, ?, [, ]) and ':' can never collide or inject."""
    return quote(value, safe="")


def _redact_url_credentials(raw_url: str) -> str:
    """Mask userinfo, query passwords, and schemeless raw secrets before surfacing in errors."""
    cleaned = raw_url.strip()
    if not cleaned:
        return ""
    if "://" not in cleaned:
        return "[REDACTED_URL]"
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return "[REDACTED_URL]"

    netloc = parts.netloc
    if "@" in netloc:
        userinfo, hostport = netloc.rsplit("@", 1)
        if ":" in userinfo:
            username, _password = userinfo.split(":", 1)
            netloc = f"{username}:***@{hostport}"
        else:
            netloc = f"***@{hostport}"
    query = _QUERY_PASSWORD_RE.sub(r"\1\2***", parts.query) if parts.query else parts.query
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def validate_redis_url(url: str) -> str:
    """Validate MEMOHUB_REDIS_URL strictly, raising ConfigurationError without leaking secrets."""
    cleaned = url.strip()
    if not cleaned:
        raise ConfigurationError(
            "MEMOHUB_REDIS_URL must be set when MEMOHUB_ENABLE_REDIS=true "
            "(expected redis://, rediss://, or unix:// URL)."
        )

    redacted = _redact_url_credentials(cleaned)
    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        raise ConfigurationError(f"Invalid MEMOHUB_REDIS_URL {redacted!r}.") from exc

    scheme = parts.scheme.lower()
    if scheme not in _ALLOWED_REDIS_SCHEMES:
        raise ConfigurationError(
            f"Unsupported MEMOHUB_REDIS_URL scheme {parts.scheme!r} in {redacted!r}; "
            "only redis://, rediss://, and unix:// are allowed."
        )

    if scheme == "unix":
        if not parts.path.strip():
            raise ConfigurationError(
                f"Invalid MEMOHUB_REDIS_URL {redacted!r}: unix:// URL must specify a socket path."
            )
        return cleaned

    if not parts.hostname:
        raise ConfigurationError(
            f"Invalid MEMOHUB_REDIS_URL {redacted!r}: missing Redis hostname."
        )
    try:
        port = parts.port
    except ValueError as exc:
        raise ConfigurationError(
            f"Invalid MEMOHUB_REDIS_URL {redacted!r}: invalid port."
        ) from exc
    if port is not None and not (1 <= port <= 65535):
        raise ConfigurationError(
            f"Invalid MEMOHUB_REDIS_URL {redacted!r}: port must be between 1 and 65535."
        )
    return cleaned


def compute_caller_cache_scope(ctx: RequestContext) -> str:
    """Return deterministic 16-char SHA-256 digest binding tenant, user, agent, and exact roles."""
    payload = json.dumps(
        [ctx.tenant_id, ctx.user_id, ctx.agent_id, sorted(set(ctx.roles))],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_profile_cache_key(ctx: RequestContext, space_id: str, subject_id: str) -> str:
    """Build collision-free, ACL-caller-scoped profile cache key."""
    caller_scope = compute_caller_cache_scope(ctx)
    return (
        f"mh:v1:t:{_encode_key_part(ctx.tenant_id)}"
        f":sp:{_encode_key_part(space_id)}"
        f":subj:{_encode_key_part(subject_id)}"
        f":c:{caller_scope}"
    )


def build_subject_invalidation_pattern(
    tenant_id: str,
    space_id: str | None,
    subject_id: str,
) -> str:
    """Build wildcard-injection-safe invalidation pattern for a subject in one or all spaces."""
    enc_tenant = _encode_key_part(tenant_id)
    enc_subject = _encode_key_part(subject_id)
    if space_id is None:
        return f"mh:v1:t:{enc_tenant}:sp:*:subj:{enc_subject}:*"
    return f"mh:v1:t:{enc_tenant}:sp:{_encode_key_part(space_id)}:subj:{enc_subject}:*"


def build_space_invalidation_pattern(tenant_id: str, space_id: str) -> str:
    """Build wildcard-injection-safe invalidation pattern for an entire space."""
    return f"mh:v1:t:{_encode_key_part(tenant_id)}:sp:{_encode_key_part(space_id)}:*"


def build_session_seen_cache_key(
    ctx: RequestContext, space_id: str, session_id: str
) -> str:
    """Build caller-scope-isolated key for cross-turn recall session deduplication."""
    caller_scope = compute_caller_cache_scope(ctx)
    return (
        f"mh:v1:t:{_encode_key_part(ctx.tenant_id)}"
        f":sp:{_encode_key_part(space_id)}"
        f":seen:{caller_scope}"
        f":sid:{_encode_key_part(session_id)}"
    )


def build_session_seen_invalidation_pattern(
    tenant_id: str, space_id: str | None
) -> str:
    """Build invalidation pattern for session seen keys in one space or across a tenant."""
    enc_tenant = _encode_key_part(tenant_id)
    if space_id is None:
        return f"mh:v1:t:{enc_tenant}:sp:*:seen:*"
    return f"mh:v1:t:{enc_tenant}:sp:{_encode_key_part(space_id)}:seen:*"


def build_mental_model_cache_key(
    tenant_id: str, space_id: str, caller_scope: str, slug: str
) -> str:
    """Build caller-scope-isolated cache key for a zero-LLM Mental Model read."""
    return (
        f"mh:v1:t:{_encode_key_part(tenant_id)}"
        f":sp:{_encode_key_part(space_id)}"
        f":mm:{caller_scope}"
        f":slug:{_encode_key_part(slug)}"
    )


def build_mental_model_invalidation_pattern(
    tenant_id: str, space_id: str | None
) -> str:
    """Build wildcard invalidation pattern for Mental Model cache entries."""
    enc_tenant = _encode_key_part(tenant_id)
    if space_id is None:
        return f"mh:v1:t:{enc_tenant}:sp:*:mm:*"
    return f"mh:v1:t:{enc_tenant}:sp:{_encode_key_part(space_id)}:mm:*"


def build_lock_key(lock_name: str) -> str:
    """Build percent-encoded Redis key for a distributed lock."""
    return f"mh:v1:lock:{_encode_key_part(lock_name)}"


def build_tenant_quota_cache_key(tenant_id: str) -> str:
    """Build percent-encoded hot-cache key for a tenant's quota record."""
    return f"mh:v1:quota:t:{_encode_key_part(tenant_id)}"


def build_qps_ratelimit_key(tenant_id: str) -> str:
    """Build percent-encoded Redis key for a tenant's sliding-window QPS limiter."""
    return f"mh:v1:rl:qps:{_encode_key_part(tenant_id)}"


def _validate_qps_params(limit: int, window_s: float) -> tuple[int, float]:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be an integer >= 1")
    if (
        isinstance(window_s, bool)
        or not isinstance(window_s, (int, float))
        or not math.isfinite(float(window_s))
        or float(window_s) <= 0.0
    ):
        raise ValueError("window_s must be a positive finite number")
    return int(limit), float(window_s)


class HotCacheBackend(ABC):
    """Abstract pluggable hot cache storing only ACL-authorized caller-scoped entries."""

    @abstractmethod
    async def get_json(self, key: str) -> Any | None:
        """Fetch and decode a JSON value by key, returning None on miss or expiration."""

    @abstractmethod
    async def set_json(self, key: str, value: Any, *, ttl_s: int | None = None) -> None:
        """Serialize and store a JSON value with an optional TTL override in seconds."""

    @abstractmethod
    async def delete(self, *keys: str) -> int:
        """Delete one or more exact keys and return the number of live keys removed."""

    @abstractmethod
    async def delete_pattern(self, pattern: str) -> int:
        """Delete all keys matching a glob pattern and return the number of live keys removed."""

    @abstractmethod
    async def count_subject_keys(
        self,
        tenant_id: str,
        space_id: str | None,
        subject_id: str,
    ) -> int:
        """Count live cached keys for a subject in one or all spaces (strictly read-only)."""

    @abstractmethod
    async def aclose(self) -> None:
        """Release resources associated with this cache backend."""

    async def get_profile(
        self,
        ctx: RequestContext,
        space_id: str,
        subject_id: str,
    ) -> UserProfile | None:
        """Return a cached UserProfile scoped strictly to the caller's identity and roles."""
        key = build_profile_cache_key(ctx, space_id, subject_id)
        payload = await self.get_json(key)
        if payload is None:
            return None
        try:
            profile = UserProfile.model_validate(payload)
        except (ValidationError, ValueError, TypeError):
            await self.delete(key)
            return None
        if (
            profile.tenant_id != ctx.tenant_id
            or profile.space_id != space_id
            or profile.subject_id != subject_id
        ):
            await self.delete(key)
            return None
        return profile

    async def set_profile(
        self,
        ctx: RequestContext,
        space_id: str,
        subject_id: str,
        profile: UserProfile,
        *,
        ttl_s: int | None = None,
    ) -> None:
        """Cache an already-authorized UserProfile bound to the caller's scope."""
        if (
            profile.tenant_id != ctx.tenant_id
            or profile.space_id != space_id
            or profile.subject_id != subject_id
        ):
            raise ValueError(
                "Refusing to cache UserProfile whose tenant_id/space_id/subject_id "
                "does not match request scope."
            )
        key = build_profile_cache_key(ctx, space_id, subject_id)
        await self.set_json(key, profile.model_dump(mode="json"), ttl_s=ttl_s)

    async def invalidate_subject(
        self,
        tenant_id: str,
        space_id: str | None,
        subject_id: str,
    ) -> int:
        """Invalidate all cached entries for a subject in one space or across all tenant spaces."""
        pattern = build_subject_invalidation_pattern(tenant_id, space_id, subject_id)
        return await self.delete_pattern(pattern)

    async def invalidate_space(self, tenant_id: str, space_id: str) -> int:
        """Invalidate all cached entries within a tenant space."""
        pattern = build_space_invalidation_pattern(tenant_id, space_id)
        return await self.delete_pattern(pattern)

    async def get_session_seen_ids(
        self, ctx: RequestContext, space_id: str, session_id: str
    ) -> list[str]:
        """Fetch caller-scope-isolated recently returned IDs for session_id."""
        cleaned_sid = session_id.strip()
        if not cleaned_sid:
            return []
        key = build_session_seen_cache_key(ctx, space_id, cleaned_sid)
        payload = await self.get_json(key)
        if payload is None:
            return []
        if not isinstance(payload, list):
            await self.delete(key)
            return []
        return [str(x) for x in payload if isinstance(x, str) and x]

    async def add_session_seen_ids(
        self,
        ctx: RequestContext,
        space_id: str,
        session_id: str,
        ids: list[str],
        *,
        max_ids: int = 500,
        ttl_s: int = 3600,
    ) -> list[str]:
        """Append returned IDs to a bounded caller-scope-isolated session seen set."""
        cleaned_sid = session_id.strip()
        if not cleaned_sid or not ids:
            return []
        existing = await self.get_session_seen_ids(ctx, space_id, cleaned_sid)
        merged = list(dict.fromkeys([*existing, *[i for i in ids if i]]))
        if len(merged) > max_ids:
            merged = merged[-max_ids:]
        key = build_session_seen_cache_key(ctx, space_id, cleaned_sid)
        await self.set_json(key, merged, ttl_s=max(1, int(ttl_s)))
        return merged

    async def invalidate_session_seen(
        self, tenant_id: str, space_id: str | None
    ) -> int:
        """Invalidate session seen sets for one space or an entire tenant (e.g. on erasure)."""
        pattern = build_session_seen_invalidation_pattern(tenant_id, space_id)
        return await self.delete_pattern(pattern)

    async def get_mental_model(
        self, tenant_id: str, space_id: str, caller_scope: str, slug: str
    ) -> dict[str, Any] | None:
        """Return a cached Mental Model payload scoped strictly to caller_scope."""
        key = build_mental_model_cache_key(tenant_id, space_id, caller_scope, slug)
        payload = await self.get_json(key)
        if payload is None:
            return None
        if not isinstance(payload, dict):
            await self.delete(key)
            return None
        return payload

    async def set_mental_model(
        self,
        tenant_id: str,
        space_id: str,
        caller_scope: str,
        slug: str,
        payload: dict[str, Any],
        *,
        ttl_s: int | None = None,
    ) -> None:
        """Cache an authorized Mental Model payload under caller_scope."""
        key = build_mental_model_cache_key(tenant_id, space_id, caller_scope, slug)
        await self.set_json(key, payload, ttl_s=ttl_s)

    async def invalidate_space_mental_models(
        self, tenant_id: str, space_id: str | None
    ) -> int:
        """Invalidate cached Mental Models for one space or an entire tenant."""
        pattern = build_mental_model_invalidation_pattern(tenant_id, space_id)
        return await self.delete_pattern(pattern)

    async def get_tenant_quota(self, tenant_id: str) -> dict[str, Any] | None:
        """Return a cached tenant quota dict payload, self-healing corrupted non-dict values."""
        key = build_tenant_quota_cache_key(tenant_id)
        payload = await self.get_json(key)
        if payload is None:
            return None
        if not isinstance(payload, dict):
            await self.delete(key)
            return None
        return payload

    async def set_tenant_quota(
        self,
        tenant_id: str,
        payload: dict[str, Any],
        *,
        ttl_s: int = 5,
    ) -> None:
        """Cache a tenant quota dict payload with a short TTL (default 5s)."""
        if not isinstance(payload, dict):
            raise ValueError("Tenant quota cache payload must be a dict.")
        key = build_tenant_quota_cache_key(tenant_id)
        await self.set_json(key, payload, ttl_s=ttl_s)

    async def invalidate_tenant_quota(self, tenant_id: str) -> None:
        """Invalidate a tenant's cached quota payload immediately on update."""
        key = build_tenant_quota_cache_key(tenant_id)
        await self.delete(key)

    @abstractmethod
    async def check_and_increment_qps(
        self,
        tenant_id: str,
        *,
        limit: int,
        window_s: float = 1.0,
    ) -> tuple[bool, int, int]:
        """Atomically check and record a sliding-window QPS hit: (allowed, count, retry_after_s)."""


class InProcessHotCache(HotCacheBackend):
    """Zero-dependency bounded LRU + TTL hot cache for Personal and single-node Team deployments."""

    def __init__(
        self,
        ttl_s: int = 120,
        max_entries: int = 4096,
        *,
        _clock: Callable[[], float] | None = None,
    ) -> None:
        if ttl_s < 1:
            raise ValueError("ttl_s must be >= 1")
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        self._default_ttl_s = int(ttl_s)
        self._max_entries = int(max_entries)
        self._clock = _clock or time.monotonic
        self._entries: OrderedDict[str, tuple[float, str]] = OrderedDict()
        self._qps_windows: dict[str, deque[float]] = {}

    def _prune_expired(self, now: float) -> None:
        expired = [k for k, (exp, _raw) in self._entries.items() if exp <= now]
        for key in expired:
            self._entries.pop(key, None)

    async def get_json(self, key: str) -> Any | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        expires_at, raw = entry
        if expires_at <= self._clock():
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        try:
            return json.loads(raw)
        except ValueError:
            self._entries.pop(key, None)
            return None

    async def set_json(self, key: str, value: Any, *, ttl_s: int | None = None) -> None:
        effective_ttl = self._default_ttl_s if ttl_s is None else int(ttl_s)
        if effective_ttl <= 0:
            self._entries.pop(key, None)
            return
        now = self._clock()
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if key not in self._entries and len(self._entries) >= self._max_entries:
            self._prune_expired(now)
            while len(self._entries) >= self._max_entries:
                self._entries.popitem(last=False)
        self._entries[key] = (now + float(effective_ttl), raw)
        self._entries.move_to_end(key)

    async def delete(self, *keys: str) -> int:
        if not keys:
            return 0
        now = self._clock()
        removed = 0
        for key in keys:
            entry = self._entries.pop(key, None)
            if entry is not None and entry[0] > now:
                removed += 1
        return removed

    async def delete_pattern(self, pattern: str) -> int:
        now = self._clock()
        matching = [key for key in self._entries if fnmatch.fnmatchcase(key, pattern)]
        removed = 0
        for key in matching:
            entry = self._entries.pop(key, None)
            if entry is not None and entry[0] > now:
                removed += 1
        return removed

    async def count_subject_keys(
        self,
        tenant_id: str,
        space_id: str | None,
        subject_id: str,
    ) -> int:
        pattern = build_subject_invalidation_pattern(tenant_id, space_id, subject_id)
        now = self._clock()
        return sum(
            1
            for key, (expires_at, _raw) in self._entries.items()
            if expires_at > now and fnmatch.fnmatchcase(key, pattern)
        )

    async def check_and_increment_qps(
        self,
        tenant_id: str,
        *,
        limit: int,
        window_s: float = 1.0,
    ) -> tuple[bool, int, int]:
        eff_limit, eff_window = _validate_qps_params(limit, window_s)
        now = self._clock()
        cutoff = now - eff_window
        dq = self._qps_windows.get(tenant_id)
        if dq is None:
            if len(self._qps_windows) >= self._max_entries:
                stale = [
                    tid
                    for tid, win in self._qps_windows.items()
                    if not win or win[-1] <= cutoff
                ]
                for tid in stale:
                    self._qps_windows.pop(tid, None)
            dq = deque()
            self._qps_windows[tenant_id] = dq
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= eff_limit:
            wait_s = dq[0] + eff_window - now
            retry_after = max(1, math.ceil(wait_s))
            return False, len(dq), retry_after
        dq.append(now)
        return True, len(dq), 0

    async def aclose(self) -> None:
        self._entries.clear()
        self._qps_windows.clear()


class RedisHotCache(HotCacheBackend):
    """Async Redis hot cache using SCAN + DEL for non-blocking prefix invalidation."""

    def __init__(
        self,
        redis_client: Any,
        *,
        ttl_s: int = 120,
        scan_count: int = 200,
        close_callback: Callable[[], Awaitable[None]] | None = None,
        _clock: Callable[[], float] | None = None,
    ) -> None:
        if ttl_s < 1:
            raise ValueError("ttl_s must be >= 1")
        if scan_count < 1:
            raise ValueError("scan_count must be >= 1")
        self._client = redis_client
        self._default_ttl_s = int(ttl_s)
        self._scan_count = int(scan_count)
        self._close_callback = close_callback
        self._clock = _clock

    async def get_json(self, key: str) -> Any | None:
        raw = await self._client.get(key)
        if raw is None:
            return None
        try:
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8", errors="strict")
            return json.loads(raw)
        except (ValueError, TypeError):
            await self.delete(key)
            return None

    async def set_json(self, key: str, value: Any, *, ttl_s: int | None = None) -> None:
        effective_ttl = self._default_ttl_s if ttl_s is None else int(ttl_s)
        if effective_ttl <= 0:
            await self.delete(key)
            return
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        await self._client.set(key, raw, ex=effective_ttl)

    async def delete(self, *keys: str) -> int:
        if not keys:
            return 0
        deleted = await self._client.delete(*keys)
        return int(deleted)

    async def delete_pattern(self, pattern: str) -> int:
        cursor: int = 0
        total_deleted = 0
        while True:
            next_cursor, batch = await self._client.scan(
                cursor=cursor,
                match=pattern,
                count=self._scan_count,
            )
            if batch:
                keys = [
                    item.decode("utf-8") if isinstance(item, (bytes, bytearray)) else str(item)
                    for item in batch
                ]
                total_deleted += int(await self._client.delete(*keys))
            if isinstance(next_cursor, (bytes, bytearray)):
                cursor = int(next_cursor.decode("utf-8"))
            else:
                cursor = int(next_cursor)
            if cursor == 0:
                break
        return total_deleted

    async def count_subject_keys(
        self,
        tenant_id: str,
        space_id: str | None,
        subject_id: str,
    ) -> int:
        pattern = build_subject_invalidation_pattern(tenant_id, space_id, subject_id)
        cursor: int = 0
        matched: set[str] = set()
        while True:
            next_cursor, batch = await self._client.scan(
                cursor=cursor,
                match=pattern,
                count=self._scan_count,
            )
            if batch:
                for item in batch:
                    key = (
                        item.decode("utf-8")
                        if isinstance(item, (bytes, bytearray))
                        else str(item)
                    )
                    matched.add(key)
            if isinstance(next_cursor, (bytes, bytearray)):
                cursor = int(next_cursor.decode("utf-8"))
            else:
                cursor = int(next_cursor)
            if cursor == 0:
                break
        return len(matched)

    async def check_and_increment_qps(
        self,
        tenant_id: str,
        *,
        limit: int,
        window_s: float = 1.0,
    ) -> tuple[bool, int, int]:
        eff_limit, eff_window = _validate_qps_params(limit, window_s)
        key = build_qps_ratelimit_key(tenant_id)
        now_s = self._clock() if self._clock is not None else time.time()
        now_ms = int(round(now_s * 1000.0))
        window_ms = max(1, int(round(eff_window * 1000.0)))
        member = f"{now_ms}:{uuid.uuid4().hex}"
        raw_res = await self._client.eval(
            REDIS_QPS_SLIDING_WINDOW_LUA,
            1,
            key,
            now_ms,
            window_ms,
            eff_limit,
            member,
        )
        allowed = bool(int(raw_res[0]))
        current = int(raw_res[1])
        retry_after = 0 if allowed else max(1, int(raw_res[2]))
        return allowed, current, retry_after

    async def aclose(self) -> None:
        if self._close_callback is not None:
            await self._close_callback()


class DistributedLockBackend(ABC):
    """Abstract async distributed mutex for coordinating workers across replicas."""

    @abstractmethod
    def acquire(
        self,
        lock_name: str,
        *,
        ttl_ms: int | None = None,
        wait_timeout_s: float = 10.0,
    ) -> AbstractAsyncContextManager[None]:
        """Acquire a named mutual-exclusion lock as an async context manager."""

    @abstractmethod
    async def aclose(self) -> None:
        """Release resources associated with this lock backend."""


@dataclass
class _InProcessLockSlot:
    lock: asyncio.Lock
    waiters: int = 0


class InProcessDistributedLock(DistributedLockBackend):
    """Zero-dependency per-key asyncio.Lock manager with reference-counted cleanup."""

    def __init__(self, default_ttl_ms: int = 30000) -> None:
        if default_ttl_ms < 1:
            raise ValueError("default_ttl_ms must be >= 1")
        self._default_ttl_ms = int(default_ttl_ms)
        self._slots: dict[str, _InProcessLockSlot] = {}

    @asynccontextmanager
    async def acquire(
        self,
        lock_name: str,
        *,
        ttl_ms: int | None = None,
        wait_timeout_s: float = 10.0,
    ) -> AsyncIterator[None]:
        if not lock_name or not lock_name.strip():
            raise ValueError("lock_name must be non-empty")
        if ttl_ms is not None and ttl_ms < 1:
            raise ValueError("ttl_ms must be >= 1")
        if not math.isfinite(wait_timeout_s) or wait_timeout_s < 0.0:
            raise ValueError("wait_timeout_s must be a finite number >= 0")

        slot = self._slots.get(lock_name)
        if slot is None:
            slot = _InProcessLockSlot(lock=asyncio.Lock())
            self._slots[lock_name] = slot
        slot.waiters += 1
        acquired = False
        try:
            if wait_timeout_s == 0.0:
                if slot.lock.locked():
                    raise TimeoutError(
                        f"Timed out waiting for in-process lock {lock_name!r} after 0.0s"
                    )
                await slot.lock.acquire()
            else:
                try:
                    await asyncio.wait_for(slot.lock.acquire(), timeout=wait_timeout_s)
                except TimeoutError as exc:
                    raise TimeoutError(
                        f"Timed out waiting for in-process lock {lock_name!r} "
                        f"after {wait_timeout_s}s"
                    ) from exc
            acquired = True
            yield
        finally:
            if acquired:
                slot.lock.release()
            slot.waiters -= 1
            if (
                slot.waiters == 0
                and not slot.lock.locked()
                and self._slots.get(lock_name) is slot
            ):
                self._slots.pop(lock_name, None)

    async def aclose(self) -> None:
        self._slots.clear()


class RedisDistributedLock(DistributedLockBackend):
    """Redis distributed mutex using SET NX PX with unique token and atomic Lua unlock."""

    def __init__(
        self,
        redis_client: Any,
        *,
        default_ttl_ms: int = 30000,
        retry_initial_s: float = 0.01,
        retry_max_s: float = 0.1,
        close_callback: Callable[[], Awaitable[None]] | None = None,
        _clock: Callable[[], float] | None = None,
    ) -> None:
        if default_ttl_ms < 1:
            raise ValueError("default_ttl_ms must be >= 1")
        if retry_initial_s <= 0.0 or retry_max_s < retry_initial_s:
            raise ValueError("retry_initial_s must be > 0 and <= retry_max_s")
        self._client = redis_client
        self._default_ttl_ms = int(default_ttl_ms)
        self._retry_initial_s = float(retry_initial_s)
        self._retry_max_s = float(retry_max_s)
        self._close_callback = close_callback
        self._clock = _clock or time.monotonic

    @asynccontextmanager
    async def acquire(
        self,
        lock_name: str,
        *,
        ttl_ms: int | None = None,
        wait_timeout_s: float = 10.0,
    ) -> AsyncIterator[None]:
        if not lock_name or not lock_name.strip():
            raise ValueError("lock_name must be non-empty")
        effective_ttl_ms = self._default_ttl_ms if ttl_ms is None else int(ttl_ms)
        if effective_ttl_ms < 1:
            raise ValueError("ttl_ms must be >= 1")
        if not math.isfinite(wait_timeout_s) or wait_timeout_s < 0.0:
            raise ValueError("wait_timeout_s must be a finite number >= 0")

        key = build_lock_key(lock_name)
        token = uuid.uuid4().hex
        deadline = self._clock() + wait_timeout_s
        delay = self._retry_initial_s

        while True:
            acquired = await self._client.set(key, token, nx=True, px=effective_ttl_ms)
            if acquired:
                break
            remaining = deadline - self._clock()
            if remaining <= 0.0:
                raise TimeoutError(
                    f"Timed out acquiring Redis lock {lock_name!r} after {wait_timeout_s}s"
                )
            await asyncio.sleep(min(delay, remaining))
            delay = min(delay * 2.0, self._retry_max_s)

        try:
            yield
        finally:
            await self._client.eval(REDIS_UNLOCK_LUA, 1, key, token)

    async def aclose(self) -> None:
        if self._close_callback is not None:
            await self._close_callback()


def build_cache_and_lock(
    cfg: Settings,
    *,
    redis_client: Any | None = None,
) -> tuple[HotCacheBackend, DistributedLockBackend]:
    """Construct matching hot cache and distributed lock backends from Settings (fail-fast)."""
    if not cfg.enable_redis:
        return (
            InProcessHotCache(ttl_s=cfg.redis_cache_ttl_s),
            InProcessDistributedLock(default_ttl_ms=cfg.redis_lock_ttl_ms),
        )

    validated_url = validate_redis_url(cfg.redis_url)
    close_callback: Callable[[], Awaitable[None]] | None = None

    if redis_client is None:
        try:
            import redis.asyncio as aioredis
        except ImportError as exc:
            raise ConfigurationError(
                "MEMOHUB_ENABLE_REDIS=true requires the optional 'redis' package "
                "(install with `uv sync --extra team`)."
            ) from exc

        client: Any = aioredis.from_url(validated_url, decode_responses=True)
        closed_flag = False

        async def _close_owned_client() -> None:
            nonlocal closed_flag
            if closed_flag:
                return
            closed_flag = True
            aclose_fn = getattr(client, "aclose", None)
            if callable(aclose_fn):
                await aclose_fn()
            else:
                close_fn = getattr(client, "close", None)
                if callable(close_fn):
                    res = close_fn()
                    if hasattr(res, "__await__"):
                        await res

        close_callback = _close_owned_client
    else:
        client = redis_client

    cache = RedisHotCache(
        client,
        ttl_s=cfg.redis_cache_ttl_s,
        close_callback=close_callback,
    )
    lock = RedisDistributedLock(
        client,
        default_ttl_ms=cfg.redis_lock_ttl_ms,
        close_callback=close_callback,
    )
    return cache, lock

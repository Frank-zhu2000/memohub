"""TDD tests for pluggable hot cache and distributed lock backends (v1.0-M1)."""

from __future__ import annotations

import asyncio
import fnmatch
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from memohub.config import Settings
from memohub.core.cache_lock import (
    DistributedLockBackend,
    HotCacheBackend,
    InProcessDistributedLock,
    InProcessHotCache,
    RedisDistributedLock,
    RedisHotCache,
    build_cache_and_lock,
    build_lock_key,
    build_profile_cache_key,
    compute_caller_cache_scope,
    validate_redis_url,
)
from memohub.exceptions import ConfigurationError
from memohub.models import RequestContext, UserProfile


class _ManualClock:
    """Deterministic monotonic clock for testing TTL expiry without real sleeps."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeAsyncRedis:
    """Async Redis double supporting SET NX PX, TTL, paginated SCAN, DEL, and Lua scripts."""

    def __init__(self, clock: _ManualClock | None = None, *, scan_page_size: int = 2) -> None:
        self._clock = clock or _ManualClock()
        self._scan_page_size = max(1, scan_page_size)
        self._store: dict[str, tuple[str, float | None]] = {}
        self._zsets: dict[str, tuple[dict[str, float], float | None]] = {}
        self._scan_cursors: dict[int, tuple[list[str], int]] = {}
        self._next_scan_cursor = 1
        self.set_calls: list[dict[str, Any]] = []
        self.scan_calls: list[dict[str, Any]] = []
        self.delete_calls: list[tuple[str, ...]] = []
        self.eval_calls: list[dict[str, Any]] = []
        self.closed = False

    def _is_expired(self, key: str) -> bool:
        entry = self._store.get(key)
        if entry is None:
            return True
        _val, expires_at = entry
        if expires_at is not None and expires_at <= self._clock():
            self._store.pop(key, None)
            return True
        return False

    def _prune_all(self) -> None:
        now = self._clock()
        expired = [k for k, (_v, exp) in self._store.items() if exp is not None and exp <= now]
        for key in expired:
            self._store.pop(key, None)

    async def get(self, key: str) -> str | None:
        if self._is_expired(key):
            return None
        return self._store[key][0]

    async def set(
        self,
        key: str,
        value: str,
        *,
        ex: int | None = None,
        px: int | None = None,
        nx: bool = False,
    ) -> bool | None:
        self.set_calls.append({"key": key, "value": value, "ex": ex, "px": px, "nx": nx})
        if nx and not self._is_expired(key):
            return None
        expires_at: float | None = None
        if px is not None:
            expires_at = self._clock() + (px / 1000.0)
        elif ex is not None:
            expires_at = self._clock() + float(ex)
        self._store[key] = (value, expires_at)
        return True

    async def delete(self, *keys: str) -> int:
        self.delete_calls.append(tuple(keys))
        removed = 0
        for key in keys:
            if not self._is_expired(key):
                self._store.pop(key, None)
                removed += 1
        return removed

    async def scan(
        self,
        cursor: int = 0,
        match: str | None = None,
        count: int | None = None,
    ) -> tuple[int, list[str]]:
        self.scan_calls.append({"cursor": cursor, "match": match, "count": count})
        self._prune_all()
        cursor_int = int(cursor)
        if cursor_int == 0:
            snapshot = sorted(self._store.keys())
            start = 0
        else:
            snapshot, start = self._scan_cursors.pop(cursor_int, ([], 0))
        page_size = self._scan_page_size
        raw_page = snapshot[start : start + page_size]
        next_start = start + page_size
        if next_start < len(snapshot):
            next_cursor = self._next_scan_cursor
            self._next_scan_cursor += 1
            self._scan_cursors[next_cursor] = (snapshot, next_start)
        else:
            next_cursor = 0
        page = [k for k in raw_page if k in self._store]
        if match is not None:
            page = [k for k in page if fnmatch.fnmatchcase(k, match)]
        return next_cursor, page

    async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
        self.eval_calls.append(
            {"script": script, "numkeys": numkeys, "keys_and_args": keys_and_args}
        )
        assert numkeys == 1
        if 'redis.call("get", KEYS[1]) == ARGV[1]' in script:
            assert 'redis.call("del", KEYS[1])' in script
            key = str(keys_and_args[0])
            expected_token = str(keys_and_args[1])
            current = await self.get(key)
            if current == expected_token:
                return await self.delete(key)
            return 0
        if "ZREMRANGEBYSCORE" in script:
            for token in ("ZCARD", "ZRANGE", "ZADD", "PEXPIRE"):
                assert token in script, f"Missing {token} in QPS Lua script"
            key = str(keys_and_args[0])
            now_ms = float(keys_and_args[1])
            window_ms = float(keys_and_args[2])
            limit = int(keys_and_args[3])
            member = str(keys_and_args[4])
            now_s = self._clock()
            zentry = self._zsets.get(key)
            if zentry is not None and zentry[1] is not None and zentry[1] <= now_s:
                self._zsets.pop(key, None)
                zentry = None
            members: dict[str, float] = {} if zentry is None else dict(zentry[0])
            cutoff = now_ms - window_ms
            members = {m: score for m, score in members.items() if score > cutoff}
            count = len(members)
            if count >= limit:
                oldest_ms = min(members.values())
                wait_ms = (oldest_ms + window_ms) - now_ms
                retry_after_s = max(1, math.ceil(wait_ms / 1000.0)) if wait_ms > 0 else 1
                self._zsets[key] = (members, zentry[1] if zentry is not None else None)
                return [0, count, retry_after_s]
            members[member] = now_ms
            ttl_ms = max(1000.0, window_ms * 2.0)
            self._zsets[key] = (members, now_s + (ttl_ms / 1000.0))
            return [1, count + 1, 0]
        raise AssertionError(f"Unexpected Lua script passed to FakeAsyncRedis.eval: {script!r}")

    async def aclose(self) -> None:
        self.closed = True


def _ctx(
    *,
    tenant_id: str = "t1",
    user_id: str = "alice",
    agent_id: str = "claude",
    roles: list[str] | None = None,
) -> RequestContext:
    return RequestContext(
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        roles=["owner"] if roles is None else roles,
    )


def _profile(
    *,
    tenant_id: str = "t1",
    space_id: str = "personal:alice",
    subject_id: str = "alice",
    static_facts: list[str] | None = None,
    dynamic_context: list[str] | None = None,
) -> UserProfile:
    return UserProfile(
        tenant_id=tenant_id,
        space_id=space_id,
        subject_id=subject_id,
        static_facts=["prefers Python"] if static_facts is None else static_facts,
        dynamic_context=["working on M1"] if dynamic_context is None else dynamic_context,
    )


def test_compute_caller_cache_scope_deterministic_and_isolated() -> None:
    """Scope digest is 16 hex chars, order/dedup invariant on roles, and strictly isolated."""
    c1 = _ctx(roles=["member", "admin", "member"])
    c2 = _ctx(roles=["admin", "member"])
    s1 = compute_caller_cache_scope(c1)
    s2 = compute_caller_cache_scope(c2)
    assert len(s1) == 16
    assert all(ch in "0123456789abcdef" for ch in s1)
    assert s1 == s2

    # Distinct tenant, user, agent, or roles MUST produce distinct scopes
    assert s1 != compute_caller_cache_scope(_ctx(tenant_id="t2", roles=["admin", "member"]))
    assert s1 != compute_caller_cache_scope(_ctx(user_id="bob", roles=["admin", "member"]))
    assert s1 != compute_caller_cache_scope(_ctx(agent_id="codex", roles=["admin", "member"]))
    assert s1 != compute_caller_cache_scope(_ctx(roles=["member"]))
    # Whitespace-padded role MUST NOT collide with canonical role (storage checks exact membership)
    assert compute_caller_cache_scope(_ctx(roles=["admin"])) != compute_caller_cache_scope(
        _ctx(roles=[" admin "])
    )


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://127.0.0.1:6379/0",
        "https://redis.internal:6379/0",
        "postgresql://user:pass@127.0.0.1:5432/db",
        "redis://",
        "rediss://",
        "unix://",
        "redis://127.0.0.1:notaport/0",
        "redis://127.0.0.1:99999/0",
    ],
)
def test_build_cache_and_lock_rejects_missing_or_invalid_redis_url_fast(bad_url: str) -> None:
    """MEMOHUB_ENABLE_REDIS=true MUST raise ConfigurationError on missing or invalid URL."""
    cfg = Settings(_env_file=None, enable_redis=True, redis_url=bad_url)
    with pytest.raises(ConfigurationError):
        build_cache_and_lock(cfg)


def test_validate_redis_url_redacts_password_in_error_messages() -> None:
    """Validation errors MUST never echo embedded Redis passwords or schemeless raw secrets."""
    from memohub.core.cache_lock import _redact_url_credentials

    secret = "redis-ultra-secret-pw-991"
    with pytest.raises(ConfigurationError) as exc_info:
        validate_redis_url(f"http://default:{secret}@127.0.0.1:6379/0")
    assert secret not in str(exc_info.value)
    assert "***" in str(exc_info.value)

    raw_secret = "my-raw-redis-secret"
    with pytest.raises(ConfigurationError) as raw_exc:
        validate_redis_url(raw_secret)
    assert raw_secret not in str(raw_exc.value)
    assert "[REDACTED_URL]" in str(raw_exc.value)
    assert _redact_url_credentials(raw_secret) == "[REDACTED_URL]"

    colonless_secret = "my-secret"
    assert (
        _redact_url_credentials(f"redis://{colonless_secret}@127.0.0.1:6379/0")
        == "redis://***@127.0.0.1:6379/0"
    )
    with pytest.raises(ConfigurationError) as colonless_exc:
        validate_redis_url(f"http://{colonless_secret}@127.0.0.1:6379/0")
    assert colonless_secret not in str(colonless_exc.value)
    assert "http://***@127.0.0.1:6379/0" in str(colonless_exc.value)

    for valid_url in (
        "redis://127.0.0.1:6379/0",
        "redis://:secret@127.0.0.1:6379/1",
        "rediss://default:secret@redis.internal:6380/2",
        "redis://[::1]:6379/0",
        "unix:///var/run/redis/redis.sock",
    ):
        assert validate_redis_url(valid_url) == valid_url


def test_personal_mode_never_imports_redis_and_enabled_fails_fast_when_missing(
    tmp_path: Path,
) -> None:
    """Subprocess probe with `redis` blocked proves zero eager import + fail-fast when enabled."""
    script = """
import importlib.abc
import sys

class _BlockRedis(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "redis" or fullname.startswith("redis."):
            raise ModuleNotFoundError(f"Blocked optional package {fullname!r}", name=fullname)
        return None

sys.meta_path.insert(0, _BlockRedis())

from memohub.config import Settings
from memohub.core.cache_lock import (
    InProcessDistributedLock,
    InProcessHotCache,
    build_cache_and_lock,
)
from memohub.exceptions import ConfigurationError

assert not any(m == "redis" or m.startswith("redis.") for m in sys.modules)

cfg_off = Settings(_env_file=None, enable_redis=False)
cache, lock = build_cache_and_lock(cfg_off)
assert isinstance(cache, InProcessHotCache)
assert isinstance(lock, InProcessDistributedLock)
assert not any(m == "redis" or m.startswith("redis.") for m in sys.modules)

cfg_on = Settings(_env_file=None, enable_redis=True, redis_url="redis://127.0.0.1:6379/0")
try:
    build_cache_and_lock(cfg_on)
except ConfigurationError as exc:
    assert "redis" in str(exc).lower()
else:
    raise AssertionError("Expected ConfigurationError when redis package is missing")
"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Subprocess redis-isolation check failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


def _make_cache_pair(backend: str) -> tuple[HotCacheBackend, _ManualClock, FakeAsyncRedis | None]:
    clock = _ManualClock()
    if backend == "inprocess":
        return InProcessHotCache(ttl_s=60, max_entries=64, _clock=clock), clock, None
    fake_redis = FakeAsyncRedis(clock=clock, scan_page_size=2)
    cfg = Settings(
        _env_file=None,
        enable_redis=True,
        redis_url="redis://127.0.0.1:6379/0",
        redis_cache_ttl_s=60,
    )
    cache, lock = build_cache_and_lock(cfg, redis_client=fake_redis)
    assert isinstance(cache, RedisHotCache)
    assert isinstance(lock, RedisDistributedLock)
    return cache, clock, fake_redis


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["inprocess", "redis"])
async def test_hot_cache_profile_isolation_ttl_invalidation_and_wildcard_safety(
    backend: str,
) -> None:
    """Verify caller isolation, TTL expiry, subject/space invalidation, and wildcard safety."""
    cache, clock, fake_redis = _make_cache_pair(backend)
    try:
        ctx_alice = _ctx(tenant_id="t1", user_id="alice", agent_id="claude", roles=["owner"])
        ctx_admin = _ctx(tenant_id="t1", user_id="admin", agent_id="claude", roles=["admin"])
        ctx_bob = _ctx(tenant_id="t1", user_id="bob", agent_id="claude", roles=["member"])
        ctx_other_tenant = _ctx(tenant_id="t2", user_id="alice", agent_id="claude", roles=["owner"])

        p_alice = _profile(tenant_id="t1", space_id="personal:alice", subject_id="alice")
        await cache.set_profile(ctx_alice, "personal:alice", "alice", p_alice)

        # 1. Exact caller hits cache and receives an isolated copy
        hit = await cache.get_profile(ctx_alice, "personal:alice", "alice")
        assert hit is not None
        assert hit.static_facts == ["prefers Python"]
        hit.static_facts.append("mutated-locally")
        hit2 = await cache.get_profile(ctx_alice, "personal:alice", "alice")
        assert hit2 is not None and hit2.static_facts == ["prefers Python"]

        # 2. Other callers (including same-tenant admin!) MUST miss Alice's private cache entry
        assert await cache.get_profile(ctx_admin, "personal:alice", "alice") is None
        assert await cache.get_profile(ctx_bob, "personal:alice", "alice") is None
        assert await cache.get_profile(ctx_other_tenant, "personal:alice", "alice") is None

        # 3. Defense-in-depth: mismatched profile metadata refuses to cache
        with pytest.raises(ValueError):
            await cache.set_profile(
                ctx_alice,
                "personal:alice",
                "alice",
                _profile(tenant_id="t2", space_id="personal:alice", subject_id="alice"),
            )

        # 4. TTL expiration clears entry cleanly
        await cache.set_profile(ctx_alice, "personal:alice", "alice", p_alice, ttl_s=10)
        clock.advance(9.0)
        assert await cache.get_profile(ctx_alice, "personal:alice", "alice") is not None
        clock.advance(2.0)
        assert await cache.get_profile(ctx_alice, "personal:alice", "alice") is None

        # 5. Multi-space subject invalidation + space invalidation + prefix non-collision
        p_t1_s1_alice = _profile(tenant_id="t1", space_id="team:eng", subject_id="alice")
        p_t1_s2_alice = _profile(tenant_id="t1", space_id="team:eng2", subject_id="alice")
        p_t1_s1_bob = _profile(tenant_id="t1", space_id="team:eng", subject_id="bob")
        p_t2_s1_alice = _profile(tenant_id="t2", space_id="team:eng", subject_id="alice")

        await cache.set_profile(ctx_alice, "team:eng", "alice", p_t1_s1_alice)
        await cache.set_profile(ctx_admin, "team:eng", "alice", p_t1_s1_alice)
        await cache.set_profile(ctx_alice, "team:eng2", "alice", p_t1_s2_alice)
        await cache.set_profile(ctx_bob, "team:eng", "bob", p_t1_s1_bob)
        await cache.set_profile(ctx_other_tenant, "team:eng", "alice", p_t2_s1_alice)

        # Invalidate alice in team:eng only -> removes both alice & admin caller scopes for team:eng
        removed_one_space = await cache.invalidate_subject("t1", "team:eng", "alice")
        assert removed_one_space == 2
        assert await cache.get_profile(ctx_alice, "team:eng", "alice") is None
        assert await cache.get_profile(ctx_admin, "team:eng", "alice") is None
        # Other spaces, subjects, and tenants stay warm
        assert await cache.get_profile(ctx_alice, "team:eng2", "alice") is not None
        assert await cache.get_profile(ctx_bob, "team:eng", "bob") is not None
        assert await cache.get_profile(ctx_other_tenant, "team:eng", "alice") is not None

        # Re-populate team:eng for alice and test space_id=None (all spaces in tenant t1)
        await cache.set_profile(ctx_alice, "team:eng", "alice", p_t1_s1_alice)
        removed_all_spaces = await cache.invalidate_subject("t1", None, "alice")
        assert removed_all_spaces == 2
        assert await cache.get_profile(ctx_alice, "team:eng", "alice") is None
        assert await cache.get_profile(ctx_alice, "team:eng2", "alice") is None
        assert await cache.get_profile(ctx_bob, "team:eng", "bob") is not None
        assert await cache.get_profile(ctx_other_tenant, "team:eng", "alice") is not None

        # Space invalidation on team:eng MUST NOT touch team:eng2 or tenant t2
        await cache.set_profile(ctx_alice, "team:eng", "alice", p_t1_s1_alice)
        await cache.set_profile(ctx_alice, "team:eng2", "alice", p_t1_s2_alice)
        removed_space = await cache.invalidate_space("t1", "team:eng")
        assert removed_space == 2  # alice + bob in team:eng
        assert await cache.get_profile(ctx_alice, "team:eng", "alice") is None
        assert await cache.get_profile(ctx_bob, "team:eng", "bob") is None
        assert await cache.get_profile(ctx_alice, "team:eng2", "alice") is not None
        assert await cache.get_profile(ctx_other_tenant, "team:eng", "alice") is not None

        # 6. Wildcard & delimiter injection defense: IDs containing *, ?, [, : MUST NOT blast peers
        wild_subject = "*:c:injected?[a-z]"
        p_wild = _profile(tenant_id="t1", space_id="team:eng2", subject_id=wild_subject)
        await cache.set_profile(ctx_alice, "team:eng2", wild_subject, p_wild)
        key_wild = build_profile_cache_key(ctx_alice, "team:eng2", wild_subject)
        assert "%2A" in key_wild
        assert "%3F" in key_wild
        assert "%5B" in key_wild
        assert "*" not in key_wild

        removed_wild = await cache.invalidate_subject("t1", None, wild_subject)
        assert removed_wild == 1
        assert await cache.get_profile(ctx_alice, "team:eng2", wild_subject) is None
        # Innocent sibling alice in team:eng2 and t2 MUST survive untouched!
        assert await cache.get_profile(ctx_alice, "team:eng2", "alice") is not None
        assert await cache.get_profile(ctx_other_tenant, "team:eng", "alice") is not None

        # Malicious wildcard tenant or space invalidation MUST NOT wipe normal entries
        assert await cache.invalidate_space("*", "*") == 0
        assert await cache.invalidate_subject("t1", "*", "*") == 0
        assert await cache.get_profile(ctx_alice, "team:eng2", "alice") is not None
        assert await cache.get_profile(ctx_other_tenant, "team:eng", "alice") is not None

        # Corrupt JSON / schema self-healing returns None and deletes bad key
        bad_key = build_profile_cache_key(ctx_alice, "team:eng", "alice")
        await cache.set_json(bad_key, {"broken": True})
        assert await cache.get_profile(ctx_alice, "team:eng", "alice") is None
        assert await cache.get_json(bad_key) is None

        if fake_redis is not None:
            # Verify paginated SCAN (never KEYS) was exercised
            assert len(fake_redis.scan_calls) > 0
            assert all(c["match"] is not None for c in fake_redis.scan_calls)
    finally:
        await cache.aclose()


@pytest.mark.asyncio
async def test_inprocess_hot_cache_lru_eviction_and_generic_json() -> None:
    """InProcessHotCache enforces max_entries LRU eviction and generic JSON CRUD."""
    cache = InProcessHotCache(ttl_s=60, max_entries=2)
    await cache.set_json("k1", {"v": 1})
    await cache.set_json("k2", {"v": 2})
    # Touch k1 so k2 becomes least-recently-used
    assert await cache.get_json("k1") == {"v": 1}
    await cache.set_json("k3", {"v": 3})
    assert await cache.get_json("k2") is None
    assert await cache.get_json("k1") == {"v": 1}
    assert await cache.get_json("k3") == {"v": 3}
    assert await cache.delete("k1", "nonexistent") == 1
    assert await cache.get_json("k1") is None
    await cache.aclose()


def _make_lock(backend: str) -> tuple[DistributedLockBackend, _ManualClock, FakeAsyncRedis | None]:
    clock = _ManualClock()
    if backend == "inprocess":
        return InProcessDistributedLock(default_ttl_ms=5000), clock, None
    fake_redis = FakeAsyncRedis(clock=clock)
    lock = RedisDistributedLock(
        fake_redis,
        default_ttl_ms=5000,
        retry_initial_s=0.005,
        retry_max_s=0.02,
    )
    return lock, clock, fake_redis


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["inprocess", "redis"])
async def test_distributed_lock_mutual_exclusion_and_timeout(backend: str) -> None:
    """Both lock implementations serialize same-key tasks, allow parallel keys, and timeout."""
    lock, _clock, fake_redis = _make_lock(backend)
    try:
        events: list[str] = []
        entered_a = asyncio.Event()
        release_a = asyncio.Event()

        async def _worker_a() -> None:
            async with lock.acquire("buffer:t1:team:eng:alice", ttl_ms=2000, wait_timeout_s=1.0):
                events.append("a_enter")
                entered_a.set()
                await release_a.wait()
                events.append("a_exit")

        async def _worker_b() -> None:
            await entered_a.wait()
            async with lock.acquire("buffer:t1:team:eng:alice", ttl_ms=2000, wait_timeout_s=1.0):
                events.append("b_enter")
                events.append("b_exit")

        task_a = asyncio.create_task(_worker_a())
        task_b = asyncio.create_task(_worker_b())
        await entered_a.wait()

        # Different lock name MUST NOT block while A holds its lock
        async with lock.acquire("buffer:t1:team:eng:bob", ttl_ms=2000, wait_timeout_s=0.2):
            events.append("other_key_ok")

        # Contending caller with short timeout MUST raise TimeoutError
        with pytest.raises(TimeoutError):
            async with lock.acquire(
                "buffer:t1:team:eng:alice", ttl_ms=2000, wait_timeout_s=0.02
            ):
                pass  # pragma: no cover

        release_a.set()
        await asyncio.gather(task_a, task_b)

        assert events == ["a_enter", "other_key_ok", "a_exit", "b_enter", "b_exit"]

        # Exception inside critical section MUST still release lock
        with pytest.raises(RuntimeError, match="boom"):
            async with lock.acquire("err:lock", ttl_ms=2000, wait_timeout_s=0.5):
                raise RuntimeError("boom")
        async with lock.acquire("err:lock", ttl_ms=2000, wait_timeout_s=0.2):
            pass

        if fake_redis is not None:
            expected_key = build_lock_key("buffer:t1:team:eng:alice")
            assert expected_key == "mh:v1:lock:buffer%3At1%3Ateam%3Aeng%3Aalice"
            assert any(
                c["key"] == expected_key and c["nx"] is True and c["px"] == 2000
                for c in fake_redis.set_calls
            )
            assert len(fake_redis.eval_calls) >= 4
    finally:
        await lock.aclose()


@pytest.mark.asyncio
async def test_redis_distributed_lock_lua_prevents_expired_holder_deleting_new_holder() -> None:
    """Holder A whose lock expired MUST NOT delete Holder B's active lock via Lua token check."""
    clock = _ManualClock()
    fake_redis = FakeAsyncRedis(clock=clock)
    lock = RedisDistributedLock(
        fake_redis,
        default_ttl_ms=500,
        retry_initial_s=0.005,
        retry_max_s=0.01,
    )
    lock_name = "dream:t1:team:eng"
    redis_key = build_lock_key(lock_name)

    holder_a_cm = lock.acquire(lock_name, ttl_ms=100, wait_timeout_s=0.5)
    await holder_a_cm.__aenter__()
    token_a = await fake_redis.get(redis_key)
    assert token_a is not None

    # Simulate lock TTL expiration while Holder A is paused
    clock.advance(0.2)
    assert await fake_redis.get(redis_key) is None

    # Holder B acquires the expired lock with a brand-new token
    holder_b_cm = lock.acquire(lock_name, ttl_ms=500, wait_timeout_s=0.5)
    await holder_b_cm.__aenter__()
    token_b = await fake_redis.get(redis_key)
    assert token_b is not None and token_b != token_a

    # Holder A now wakes up and exits -> Lua compare-and-delete MUST NOT delete Holder B's lock!
    await holder_a_cm.__aexit__(None, None, None)
    assert await fake_redis.get(redis_key) == token_b

    # Holder C MUST still be blocked while Holder B holds the lock
    with pytest.raises(TimeoutError):
        async with lock.acquire(lock_name, ttl_ms=500, wait_timeout_s=0.01):
            pass  # pragma: no cover

    # Holder B releases -> Lua token matches -> lock is deleted and Holder C can acquire
    await holder_b_cm.__aexit__(None, None, None)
    assert await fake_redis.get(redis_key) is None

    async with lock.acquire(lock_name, ttl_ms=500, wait_timeout_s=0.1):
        token_c = await fake_redis.get(redis_key)
        assert token_c is not None and token_c not in {token_a, token_b}
    assert await fake_redis.get(redis_key) is None


@pytest.mark.asyncio
async def test_build_cache_and_lock_real_redis_factory_and_idempotent_close() -> None:
    """Factory creates real redis.asyncio client lazily and supports double aclose() cleanly."""
    cfg = Settings(
        _env_file=None,
        enable_redis=True,
        redis_url="redis://127.0.0.1:6379/0",
        redis_cache_ttl_s=90,
        redis_lock_ttl_ms=15000,
    )
    cache, lock = build_cache_and_lock(cfg)
    assert isinstance(cache, RedisHotCache)
    assert isinstance(lock, RedisDistributedLock)
    await cache.aclose()
    await lock.aclose()


@pytest.mark.asyncio
async def test_hot_cache_unicode_cjk_identifiers_and_corrupt_bytes_self_heal() -> None:
    """CJK space/subject IDs encode cleanly and corrupt raw bytes self-heal as cache miss."""
    fake_redis = FakeAsyncRedis()
    cache = RedisHotCache(fake_redis, ttl_s=60)
    ctx_zh = _ctx(tenant_id="租户甲", user_id="张三", agent_id="助手", roles=["owner"])
    prof_zh = _profile(tenant_id="租户甲", space_id="团队:研发", subject_id="张三")
    await cache.set_profile(ctx_zh, "团队:研发", "张三", prof_zh)
    got = await cache.get_profile(ctx_zh, "团队:研发", "张三")
    assert got is not None and got.subject_id == "张三"
    assert await cache.invalidate_subject("租户甲", None, "张三") == 1
    assert await cache.get_profile(ctx_zh, "团队:研发", "张三") is None

    # Corrupt non-UTF8 bytes returned by Redis client self-heal cleanly
    fake_redis._store["corrupt-key"] = (b"\xff\xfe", None)  # type: ignore[assignment]
    assert await cache.get_json("corrupt-key") is None
    assert "corrupt-key" not in fake_redis._store


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["inprocess", "redis"])
async def test_hot_cache_count_subject_keys_read_only_wildcard_safe_and_ttl(
    backend: str,
) -> None:
    """count_subject_keys counts live subject keys without deleting, safe against wildcards."""
    cache, clock, fake_redis = _make_cache_pair(backend)
    try:
        ctx_alice = _ctx(tenant_id="t1", user_id="alice", agent_id="claude", roles=["owner"])
        ctx_admin = _ctx(tenant_id="t1", user_id="admin", agent_id="claude", roles=["admin"])
        ctx_bob = _ctx(tenant_id="t1", user_id="bob", agent_id="claude", roles=["member"])
        ctx_t2 = _ctx(tenant_id="t2", user_id="alice", agent_id="claude", roles=["owner"])

        p_eng_alice = _profile(tenant_id="t1", space_id="team:eng", subject_id="alice")
        p_eng2_alice = _profile(tenant_id="t1", space_id="team:eng2", subject_id="alice")
        p_eng_bob = _profile(tenant_id="t1", space_id="team:eng", subject_id="bob")
        p_t2_alice = _profile(tenant_id="t2", space_id="team:eng", subject_id="alice")

        await cache.set_profile(ctx_alice, "team:eng", "alice", p_eng_alice, ttl_s=30)
        await cache.set_profile(ctx_admin, "team:eng", "alice", p_eng_alice, ttl_s=10)
        await cache.set_profile(ctx_alice, "team:eng2", "alice", p_eng2_alice, ttl_s=30)
        await cache.set_profile(ctx_bob, "team:eng", "bob", p_eng_bob, ttl_s=30)
        await cache.set_profile(ctx_t2, "team:eng", "alice", p_t2_alice, ttl_s=30)

        wild_subject = "*:c:injected?[a-z]"
        p_wild = _profile(tenant_id="t1", space_id="team:eng", subject_id=wild_subject)
        await cache.set_profile(ctx_alice, "team:eng", wild_subject, p_wild, ttl_s=30)

        deletes_before = len(fake_redis.delete_calls) if fake_redis is not None else 0

        # Scoped space count (team:eng vs team:eng2 prefix non-collision)
        assert await cache.count_subject_keys("t1", "team:eng", "alice") == 2
        assert await cache.count_subject_keys("t1", "team:eng2", "alice") == 1
        assert await cache.count_subject_keys("t1", None, "alice") == 3
        assert await cache.count_subject_keys("t1", "team:eng", "bob") == 1
        assert await cache.count_subject_keys("t2", None, "alice") == 1

        # Wildcard safety: special chars in subject_id or wildcard probes never match peers
        assert await cache.count_subject_keys("t1", "team:eng", wild_subject) == 1
        assert await cache.count_subject_keys("t1", None, wild_subject) == 1
        assert await cache.count_subject_keys("t1", "*", "*") == 0
        assert await cache.count_subject_keys("*", None, "*") == 0

        # Strictly read-only: zero delete calls and every cached profile still hits!
        if fake_redis is not None:
            assert len(fake_redis.delete_calls) == deletes_before
        assert await cache.get_profile(ctx_alice, "team:eng", "alice") is not None
        assert await cache.get_profile(ctx_admin, "team:eng", "alice") is not None
        assert await cache.get_profile(ctx_alice, "team:eng2", "alice") is not None
        assert await cache.get_profile(ctx_alice, "team:eng", wild_subject) is not None

        # Expired keys are excluded from count
        clock.advance(15.0)
        assert await cache.count_subject_keys("t1", "team:eng", "alice") == 1
        assert await cache.count_subject_keys("t1", None, "alice") == 2

        # After invalidate_subject, count drops to 0 while peers remain untouched
        assert await cache.invalidate_subject("t1", None, "alice") == 2
        assert await cache.count_subject_keys("t1", "team:eng", "alice") == 0
        assert await cache.count_subject_keys("t1", None, "alice") == 0
        assert await cache.count_subject_keys("t1", "team:eng", "bob") == 1
        assert await cache.count_subject_keys("t2", None, "alice") == 1
    finally:
        await cache.aclose()


@pytest.mark.asyncio
async def test_redis_count_subject_keys_deduplicates_scan_duplicates() -> None:
    """Redis SCAN may return the same key across pages; count_subject_keys deduplicates."""
    ctx_alice = _ctx(tenant_id="t1", user_id="alice", agent_id="claude", roles=["owner"])
    key1 = build_profile_cache_key(ctx_alice, "team:eng", "alice")

    class _DupScanRedis:
        def __init__(self) -> None:
            self.calls = 0

        async def scan(
            self,
            cursor: int = 0,
            match: str | None = None,
            count: int | None = None,
        ) -> tuple[int, list[bytes]]:
            del match, count
            self.calls += 1
            if cursor == 0:
                return 42, [key1.encode("utf-8")]
            return 0, [key1.encode("utf-8")]

    dup_client = _DupScanRedis()
    cache = RedisHotCache(dup_client, ttl_s=60)
    assert await cache.count_subject_keys("t1", "team:eng", "alice") == 1
    assert dup_client.calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["inprocess", "redis"])
async def test_hot_cache_tenant_quota_cache_and_invalidation(backend: str) -> None:
    """Tenant quota cache supports 5s TTL, invalidation, wildcard safety, and isolation."""
    cache, clock, _fake_redis = _make_cache_pair(backend)
    try:
        assert await cache.get_tenant_quota("t1") is None
        quota_payload = {
            "tenant_id": "t1",
            "max_qps": 10,
            "monthly_token_budget": 100_000,
            "max_active_memories": 500,
            "max_storage_bytes": 1_048_576,
        }
        await cache.set_tenant_quota("t1", quota_payload)
        await cache.set_tenant_quota("t2", {"tenant_id": "t2", "max_qps": 50})
        await cache.set_tenant_quota(
            "tenant:*:wild?", {"tenant_id": "tenant:*:wild?", "max_qps": 3}
        )

        got_t1 = await cache.get_tenant_quota("t1")
        assert got_t1 == quota_payload
        # Returned copy must not mutate internal cache
        assert got_t1 is not None
        got_t1["max_qps"] = 999
        assert (await cache.get_tenant_quota("t1") or {})["max_qps"] == 10

        # Does not pollute subject key counts or collide with subject invalidation
        assert await cache.count_subject_keys("t1", None, "alice") == 0
        await cache.invalidate_subject("t1", None, "alice")
        assert await cache.get_tenant_quota("t1") is not None

        # Explicit invalidation removes only target tenant
        await cache.invalidate_tenant_quota("t1")
        assert await cache.get_tenant_quota("t1") is None
        assert (await cache.get_tenant_quota("t2") or {})["max_qps"] == 50
        assert (await cache.get_tenant_quota("tenant:*:wild?") or {})["max_qps"] == 3

        # Default 5s TTL expiration
        clock.advance(4.0)
        assert await cache.get_tenant_quota("t2") is not None
        clock.advance(2.0)
        assert await cache.get_tenant_quota("t2") is None
    finally:
        await cache.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["inprocess", "redis"])
async def test_hot_cache_qps_sliding_window_and_redis_lua_atomicity(backend: str) -> None:
    """In-process deque & Redis Lua QPS sliding windows enforce exact limits and Retry-After."""
    clock = _ManualClock(start=10_000.0)
    fake_redis: FakeAsyncRedis | None = None
    if backend == "inprocess":
        cache: HotCacheBackend = InProcessHotCache(ttl_s=60, _clock=clock)
    else:
        fake_redis = FakeAsyncRedis(clock=clock)
        cache = RedisHotCache(fake_redis, ttl_s=60, _clock=clock)

    try:
        # Invalid limit / window inputs fail fast
        with pytest.raises(ValueError):
            await cache.check_and_increment_qps("t1", limit=0)
        with pytest.raises(ValueError):
            await cache.check_and_increment_qps("t1", limit=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            await cache.check_and_increment_qps("t1", limit=2, window_s=0.0)
        with pytest.raises(ValueError):
            await cache.check_and_increment_qps("t1", limit=2, window_s=float("nan"))

        # Allow 2 calls within 1.0s window
        assert await cache.check_and_increment_qps("t1", limit=2, window_s=1.0) == (True, 1, 0)
        clock.advance(0.2)
        assert await cache.check_and_increment_qps("t1", limit=2, window_s=1.0) == (True, 2, 0)

        # 3rd call within same window rejected WITHOUT inserting (count stays 2, retry_after >= 1)
        clock.advance(0.1)
        allowed, count, retry_after = await cache.check_and_increment_qps(
            "t1", limit=2, window_s=1.0
        )
        assert (allowed, count) == (False, 2)
        assert retry_after == 1

        # Separate tenant is completely isolated
        assert await cache.check_and_increment_qps("t2", limit=1, window_s=1.0) == (True, 1, 0)
        assert await cache.check_and_increment_qps("t2", limit=1, window_s=1.0) == (False, 1, 1)

        # Advance past first call (10000.0 + 1.0 = 10001.0; currently 10000.3 -> +0.75 = 10001.05)
        clock.advance(0.75)
        assert await cache.check_and_increment_qps("t1", limit=2, window_s=1.0) == (True, 2, 0)
        # Window now holds [10000.2, 10001.05] -> next call at 10001.05 is rejected
        assert await cache.check_and_increment_qps("t1", limit=2, window_s=1.0) == (False, 2, 1)

        # Multi-second window computes ceiling retry_after accurately
        assert await cache.check_and_increment_qps("t_multi", limit=1, window_s=5.0) == (
            True,
            1,
            0,
        )
        clock.advance(0.5)
        assert await cache.check_and_increment_qps("t_multi", limit=1, window_s=5.0) == (
            False,
            1,
            5,
        )

        if fake_redis is not None:
            # Verify exact percent-encoded Redis key format and Lua script invocation
            await cache.check_and_increment_qps("tenant:a/b?*", limit=5, window_s=1.0)
            qps_evals = [c for c in fake_redis.eval_calls if "ZREMRANGEBYSCORE" in c["script"]]
            assert len(qps_evals) >= 8
            assert qps_evals[-1]["keys_and_args"][0] == "mh:v1:rl:qps:tenant%3Aa%2Fb%3F%2A"
    finally:
        await cache.aclose()




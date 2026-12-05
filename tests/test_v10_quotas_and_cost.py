"""End-to-end TDD suite for v1.0-M3: 4D quotas (429 + Retry-After), 5-op ledger, and /metrics."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import memohub.api.app as app_module
from memohub.api.app import app, get_engine
from memohub.config import Settings
from memohub.core.cache_lock import InProcessDistributedLock, InProcessHotCache
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.rerank_client import RerankClient
from memohub.core.uri_projector import UriProjector
from memohub.exceptions import ConfigurationError, QuotaExceededError
from memohub.models import RequestContext, RetainRequest
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter, deterministic_embed

_PROM_SAMPLE_RE = re.compile(
    r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{[a-zA-Z_][a-zA-Z0-9_]*=\"(?:[^\"\\\n]|\\[\"\\n])*\""
    r"(?:,[a-zA-Z_][a-zA-Z0-9_]*=\"(?:[^\"\\\n]|\\[\"\\n])*\")*\})? "
    r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$"
)


def _headers(
    tenant_id: str,
    user_id: str = "alice",
    roles: str | None = None,
    *,
    api_key: str | None = None,
    agent_id: str = "agent-1",
) -> dict[str, str]:
    hdrs: dict[str, str] = {
        "X-Tenant-Id": tenant_id,
        "X-User-Id": user_id,
        "X-Agent-Id": agent_id,
    }
    if roles is not None:
        hdrs["X-Roles"] = roles
    if api_key is not None:
        hdrs["Authorization"] = f"Bearer {api_key}"
    return hdrs


def _build_engine(
    tmp_path: Path,
    *,
    name: str = "quota_e2e.db",
    mode: str = "personal",
    api_key: str = "",
    router: Any | None = None,
    rerank_client: RerankClient | None = None,
    enable_rerank: bool = False,
    model_pricing_json: str = "",
    cache: InProcessHotCache | None = None,
    erasure_cert_signing_key: str = "test-erasure-signing-key-32bytes!",
    dream_min_facts: int = 3,
    embedding_dim: int = 16,
) -> tuple[MemoHubEngine, SqliteRepository]:
    cfg = Settings(
        _env_file=None,
        mode=mode,  # type: ignore[arg-type]
        api_key=api_key,
        embedding_dim=embedding_dim,
        buffer_turns=50,
        buffer_flush_interval_s=0.0,
        md_export_dir=str(tmp_path / f"md_{name}"),
        enable_md_projection=False,
        llm_api_key="sk-test-llm",
        llm_model="deepseek-chat",
        embedding_api_key="sk-test-embed",
        embedding_model="BAAI/bge-m3",
        enable_rerank=enable_rerank,
        rerank_base_url="https://rerank.example/v1" if enable_rerank else "",
        rerank_api_key="sk-test-rerank" if enable_rerank else "",
        rerank_model="BAAI/bge-reranker-v2-m3" if enable_rerank else "",
        model_pricing_json=model_pricing_json,
        erasure_cert_signing_key=erasure_cert_signing_key,
        dream_min_facts=dream_min_facts,
    )
    repo = SqliteRepository(str(tmp_path / name), embedding_dim=embedding_dim)
    asyncio.run(repo.init_schema())
    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=router or FakeModelRouter(dim=embedding_dim),
        projector=UriProjector(str(tmp_path / f"md_{name}"), enable_local_md=False),
        rerank_client=rerank_client,
        cache=cache or InProcessHotCache(ttl_s=120),
        lock=InProcessDistributedLock(default_ttl_ms=30000),
    )
    return engine, repo


def test_invalid_model_pricing_json_fails_fast_with_configuration_error(tmp_path: Path) -> None:
    """Invalid MEMOHUB_MODEL_PRICING_JSON raises ConfigurationError immediately at engine init."""
    for bad_json in (
        "{not-valid-json",
        '{"deepseek-chat": {"prompt": -1.0}}',
        '{"deepseek-chat": {"prompt": true}}',
    ):
        with pytest.raises(ConfigurationError):
            _build_engine(tmp_path, name="bad_pricing.db", model_pricing_json=bad_json)


def test_unconfigured_tenant_and_null_dimensions_pass_through_with_5s_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tenants without quotas (or with null fields) pass through frictionlessly and cache misses."""
    now = [1000.0]
    cache = InProcessHotCache(ttl_s=120, _clock=lambda: now[0])
    engine, repo = _build_engine(tmp_path, name="unconfigured.db", cache=cache)
    monkeypatch.setattr(app_module.settings, "mode", "personal")
    monkeypatch.setattr(app_module.settings, "api_key", "")

    quota_db_calls = 0
    orig_get_quota = repo.get_tenant_quota

    async def _counted_get_quota(tenant_id: str) -> Any:
        nonlocal quota_db_calls
        quota_db_calls += 1
        return await orig_get_quota(tenant_id)

    monkeypatch.setattr(repo, "get_tenant_quota", _counted_get_quota)

    app.dependency_overrides[get_engine] = lambda: engine
    try:
        with TestClient(app, follow_redirects=False) as client:
            client.portal.call(engine.start)
            try:
                # Multiple requests for unconfigured tenant_free hit DB only once in 5s window
                for i in range(4):
                    r = client.post(
                        "/v1/spaces/team:free/retain",
                        headers=_headers("tenant_free", "alice", "owner"),
                        json={"content": f"Free fact {i}", "visibility": "team"},
                    )
                    assert r.status_code == 202
                assert quota_db_calls == 1

                # Advance clock past 5s TTL -> triggers one fresh DB lookup
                now[0] += 6.0
                r_recall = client.post(
                    "/v1/spaces/team:free/recall",
                    headers=_headers("tenant_free", "alice", "owner"),
                    json={"query": "Free fact"},
                )
                assert r_recall.status_code == 200
                assert quota_db_calls == 2

                # Configure all-null quota record -> still completely unlimited
                r_put = client.put(
                    "/v1/tenants/tenant_null/quotas",
                    headers=_headers("tenant_null", "admin_u", "admin"),
                    json={
                        "max_qps": None,
                        "monthly_token_budget": None,
                        "max_active_memories": None,
                        "max_storage_bytes": None,
                    },
                )
                assert r_put.status_code == 200
                body = r_put.json()
                assert body["max_qps"] is None
                assert body["monthly_token_budget"] is None
                assert body["max_active_memories"] is None
                assert body["max_storage_bytes"] is None

                for i in range(3):
                    r_ok = client.post(
                        "/v1/spaces/team:null/retain",
                        headers=_headers("tenant_null", "bob", "owner"),
                        json={"content": f"Unlimited payload {i}", "visibility": "team"},
                    )
                    assert r_ok.status_code == 202
            finally:
                client.portal.call(engine.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(engine.aclose())
        asyncio.run(repo.close())


def test_max_qps_quota_429_immediate_cache_invalidation_and_tenant_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """max_qps enforces 429 + Retry-After, invalidates 5s cache on PUT, and isolates tenants."""
    now = [2000.0]
    cache = InProcessHotCache(ttl_s=120, _clock=lambda: now[0])
    engine, repo = _build_engine(tmp_path, name="qps.db", cache=cache)
    monkeypatch.setattr(app_module.settings, "mode", "personal")
    monkeypatch.setattr(app_module.settings, "api_key", "")

    app.dependency_overrides[get_engine] = lambda: engine
    try:
        with TestClient(app, follow_redirects=False) as client:
            client.portal.call(engine.start)
            try:
                # 1. Warm the 5s {"_none": True} cache for tenant_a
                r0 = client.get(
                    "/v1/spaces/team:a/profile/alice",
                    headers=_headers("tenant_a", "alice", "owner"),
                )
                assert r0.status_code == 200

                # 2. Set max_qps=2 -> MUST take effect IMMEDIATELY (not wait 5s!)
                r_set = client.put(
                    "/v1/tenants/tenant_a/quotas",
                    headers=_headers("tenant_a", "admin_a", "admin"),
                    json={"max_qps": 2},
                )
                assert r_set.status_code == 200
                assert r_set.json()["max_qps"] == 2
                assert r_set.json()["updated_by"] == "admin_a"

                r1 = client.get(
                    "/v1/spaces/team:a/profile/alice",
                    headers=_headers("tenant_a", "alice", "owner"),
                )
                r2 = client.post(
                    "/v1/spaces/team:a/recall",
                    headers=_headers("tenant_a", "alice", "owner"),
                    json={"query": "hello"},
                )
                assert r1.status_code == 200
                assert r2.status_code == 200

                # 3rd request within the same 1s window MUST return 429 + Retry-After
                r3 = client.post(
                    "/v1/spaces/team:a/retain",
                    headers=_headers("tenant_a", "alice", "owner"),
                    json={"content": "Blocked by QPS", "visibility": "team"},
                )
                assert r3.status_code == 429
                retry_after = int(r3.headers["Retry-After"])
                assert retry_after >= 1
                err = r3.json()
                assert err["quota_dimension"] == "qps"
                assert err["limit"] == 2
                assert err["current"] == 2
                assert err["retry_after_s"] == retry_after

                # Unaffected tenant_b continues succeeding cleanly
                r_b = client.post(
                    "/v1/spaces/team:b/retain",
                    headers=_headers("tenant_b", "bob", "owner"),
                    json={"content": "Tenant B works fine", "visibility": "team"},
                )
                assert r_b.status_code == 202

                # Admin governance & erasure endpoints are NEVER blocked by QPS quota
                assert (
                    client.get(
                        "/v1/tenants/tenant_a/quotas",
                        headers=_headers("tenant_a", "admin_a", "admin"),
                    ).status_code
                    == 200
                )
                assert (
                    client.get(
                        "/v1/tenants/tenant_a/usage",
                        headers=_headers("tenant_a", "admin_a", "admin"),
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        "/v1/subjects/alice/erasure",
                        headers=_headers("tenant_a", "admin_a", "admin"),
                        json={"dry_run": True},
                    ).status_code
                    == 200
                )
                assert client.get("/health").status_code == 200

                # Verify reflect does NOT double-charge QPS via internal recall -> get_profile
                now[0] += 1.5
                assert (
                    client.put(
                        "/v1/tenants/tenant_a/quotas",
                        headers=_headers("tenant_a", "admin_a", "admin"),
                        json={"max_qps": 1},
                    ).status_code
                    == 200
                )
                r_ref1 = client.post(
                    "/v1/spaces/team:a/reflect",
                    headers=_headers("tenant_a", "alice", "owner"),
                    json={"query": "anything?"},
                )
                assert r_ref1.status_code == 200
                r_ref2 = client.post(
                    "/v1/spaces/team:a/reflect",
                    headers=_headers("tenant_a", "alice", "owner"),
                    json={"query": "second call"},
                )
                assert r_ref2.status_code == 429
                assert r_ref2.json()["quota_dimension"] == "qps"

                # Raising max_qps immediately allows subsequent requests
                assert (
                    client.put(
                        "/v1/tenants/tenant_a/quotas",
                        headers=_headers("tenant_a", "admin_a", "admin"),
                        json={"max_qps": 10},
                    ).status_code
                    == 200
                )
                r_after = client.get(
                    "/v1/spaces/team:a/profile/alice",
                    headers=_headers("tenant_a", "alice", "owner"),
                )
                assert r_after.status_code == 200
            finally:
                client.portal.call(engine.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(engine.aclose())
        asyncio.run(repo.close())


def test_monthly_token_budget_quota_429_and_background_graceful_handling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """monthly_token_budget blocks over-budget ops with 429 + Retry-After >= 1 and isolates B."""
    engine, repo = _build_engine(tmp_path, name="monthly_tokens.db")
    monkeypatch.setattr(app_module.settings, "mode", "personal")
    monkeypatch.setattr(app_module.settings, "api_key", "")

    ctx_a = RequestContext(tenant_id="tenant_a", user_id="alice", agent_id="agent-1")
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        with TestClient(app, follow_redirects=False) as client:
            client.portal.call(engine.start)
            try:
                # Retain and flush to incur real usage_ledger entries in current UTC month
                r_ret = client.post(
                    "/v1/spaces/team:a/retain",
                    headers=_headers("tenant_a", "alice", "owner"),
                    json={
                        "content": "Alice maintains MemoHub distributed architecture and SQLite.",
                        "visibility": "team",
                    },
                )
                assert r_ret.status_code == 202
                written = client.portal.call(engine.flush_buffer, ctx_a, "team:a", "alice")
                assert written >= 1

                usage_resp = client.get(
                    "/v1/tenants/tenant_a/usage",
                    headers=_headers("tenant_a", "admin_a", "admin"),
                )
                assert usage_resp.status_code == 200
                consumed = usage_resp.json()["current_resources"]["current_month_tokens"]
                assert consumed > 0

                # Set monthly_token_budget <= consumed
                r_quota = client.put(
                    "/v1/tenants/tenant_a/quotas",
                    headers=_headers("tenant_a", "admin_a", "admin"),
                    json={"monthly_token_budget": consumed},
                )
                assert r_quota.status_code == 200

                # retain, recall, reflect, dream, and explicit flush_buffer MUST all reject
                for method, path, payload in (
                    (
                        "POST",
                        "/v1/spaces/team:a/retain",
                        {"content": "Over budget", "visibility": "team"},
                    ),
                    ("POST", "/v1/spaces/team:a/recall", {"query": "MemoHub"}),
                    ("POST", "/v1/spaces/team:a/reflect", {"query": "MemoHub?"}),
                    ("POST", "/v1/spaces/team:a/dream", {}),
                ):
                    resp = client.request(
                        method,
                        path,
                        headers=_headers("tenant_a", "alice", "owner"),
                        json=payload,
                    )
                    assert resp.status_code == 429, (path, resp.text)
                    assert int(resp.headers["Retry-After"]) >= 1
                    body = resp.json()
                    assert body["quota_dimension"] == "monthly_tokens"
                    assert body["limit"] == consumed
                    assert body["current"] >= consumed

                with pytest.raises(QuotaExceededError) as exc_info:
                    client.portal.call(engine.flush_buffer, ctx_a, "team:a", "alice")
                assert exc_info.value.dimension == "monthly_tokens"

                # Background flush loop handles QuotaExceededError gracefully without raising
                client.portal.call(engine.worker._run_background_flush, ctx_a, "team:a", "alice")

                # Tenant B is completely unaffected
                r_b = client.post(
                    "/v1/spaces/team:b/retain",
                    headers=_headers("tenant_b", "bob", "owner"),
                    json={"content": "Tenant B unaffected", "visibility": "team"},
                )
                assert r_b.status_code == 202

                # Admin raises budget -> tenant_a immediately unblocked
                assert (
                    client.put(
                        "/v1/tenants/tenant_a/quotas",
                        headers=_headers("tenant_a", "admin_a", "admin"),
                        json={"monthly_token_budget": consumed + 100_000},
                    ).status_code
                    == 200
                )
                r_ok = client.post(
                    "/v1/spaces/team:a/recall",
                    headers=_headers("tenant_a", "alice", "owner"),
                    json={"query": "MemoHub"},
                )
                assert r_ok.status_code == 200
            finally:
                client.portal.call(engine.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(engine.aclose())
        asyncio.run(repo.close())


def test_max_active_memories_quota_429_and_erasure_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """max_active_memories blocks new writes with 429 while allowing reads, erasure & tenant B."""
    engine, repo = _build_engine(tmp_path, name="active_mems.db")
    monkeypatch.setattr(app_module.settings, "mode", "personal")
    monkeypatch.setattr(app_module.settings, "api_key", "")

    ctx_a = RequestContext(tenant_id="tenant_a", user_id="alice", agent_id="agent-1")
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        with TestClient(app, follow_redirects=False) as client:
            client.portal.call(engine.start)
            try:
                assert (
                    client.put(
                        "/v1/tenants/tenant_a/quotas",
                        headers=_headers("tenant_a", "admin_a", "admin"),
                        json={"max_active_memories": 2},
                    ).status_code
                    == 200
                )

                # Seed 2 distinct active L1 facts
                for text in ("Alice likes Rust programming", "Alice lives in Shenzhen"):
                    r = client.post(
                        "/v1/spaces/team:a/retain",
                        headers=_headers("tenant_a", "alice", "owner"),
                        json={"content": text, "visibility": "team"},
                    )
                    assert r.status_code == 202
                flushed = client.portal.call(engine.flush_buffer, ctx_a, "team:a", "alice")
                assert flushed == 2

                # Next retain MUST return 429 active_memories
                r_blocked = client.post(
                    "/v1/spaces/team:a/retain",
                    headers=_headers("tenant_a", "alice", "owner"),
                    json={"content": "Third fact should be blocked", "visibility": "team"},
                )
                assert r_blocked.status_code == 429
                assert int(r_blocked.headers["Retry-After"]) == 60
                assert r_blocked.json()["quota_dimension"] == "active_memories"
                assert r_blocked.json()["limit"] == 2
                assert r_blocked.json()["current"] == 2

                # Dream & reflect(save_as_observation=True) are also blocked
                r_dream = client.post(
                    "/v1/spaces/team:a/dream",
                    headers=_headers("tenant_a", "alice", "owner"),
                    json={},
                )
                assert r_dream.status_code == 429
                assert r_dream.json()["quota_dimension"] == "active_memories"

                r_ref_save = client.post(
                    "/v1/spaces/team:a/reflect",
                    headers=_headers("tenant_a", "alice", "owner"),
                    json={"query": "Rust", "save_as_observation": True},
                )
                assert r_ref_save.status_code == 429
                assert r_ref_save.json()["quota_dimension"] == "active_memories"

                # Read-only recall and read-only reflect STILL succeed
                assert (
                    client.post(
                        "/v1/spaces/team:a/recall",
                        headers=_headers("tenant_a", "alice", "owner"),
                        json={"query": "Rust"},
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        "/v1/spaces/team:a/reflect",
                        headers=_headers("tenant_a", "alice", "owner"),
                        json={"query": "Rust", "save_as_observation": False},
                    ).status_code
                    == 200
                )

                # Tenant B is unaffected
                assert (
                    client.post(
                        "/v1/spaces/team:b/retain",
                        headers=_headers("tenant_b", "bob", "owner"),
                        json={"content": "Tenant B fact", "visibility": "team"},
                    ).status_code
                    == 202
                )

                # Erasure is NEVER blocked by quota and restores write headroom
                r_erase = client.delete(
                    "/v1/subjects/alice/erasure",
                    headers=_headers("tenant_a", "admin_a", "admin"),
                )
                assert r_erase.status_code == 200
                assert r_erase.json()["erased"]["items"] == 2

                r_recovered = client.post(
                    "/v1/spaces/team:a/retain",
                    headers=_headers("tenant_a", "alice", "owner"),
                    json={"content": "Recovered after erasure", "visibility": "team"},
                )
                assert r_recovered.status_code == 202
            finally:
                client.portal.call(engine.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(engine.aclose())
        asyncio.run(repo.close())


def test_max_storage_bytes_quota_429_with_utf8_chinese_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """max_storage_bytes measures UTF-8 bytes (including multi-byte Chinese) before L0 writes."""
    engine, repo = _build_engine(tmp_path, name="storage_bytes.db")
    monkeypatch.setattr(app_module.settings, "mode", "personal")
    monkeypatch.setattr(app_module.settings, "api_key", "")

    app.dependency_overrides[get_engine] = lambda: engine
    try:
        with TestClient(app, follow_redirects=False) as client:
            client.portal.call(engine.start)
            try:
                assert (
                    client.put(
                        "/v1/tenants/tenant_a/quotas",
                        headers=_headers("tenant_a", "admin_a", "admin"),
                        json={"max_storage_bytes": 60},
                    ).status_code
                    == 200
                )

                # 25 Chinese chars = 75 UTF-8 bytes (> 60 bytes even though len(str) == 25 < 60!)
                cn_payload = "中文记忆存储配额字节数超限校验测试内容字符串条目一"
                assert len(cn_payload) == 25
                assert len(cn_payload.encode()) == 75

                r_big = client.post(
                    "/v1/spaces/team:a/retain",
                    headers=_headers("tenant_a", "alice", "owner"),
                    json={"content": cn_payload, "visibility": "team"},
                )
                assert r_big.status_code == 429
                assert int(r_big.headers["Retry-After"]) == 60
                body = r_big.json()
                assert body["quota_dimension"] == "storage_bytes"
                assert body["limit"] == 60
                assert body["current"] == 75

                # Oversized business event is also rejected before write
                r_evt = client.post(
                    "/v1/spaces/team:a/events",
                    headers=_headers("tenant_a", "alice", "owner"),
                    json={
                        "adapter": "generic",
                        "external_event_id": "evt-big-1",
                        "payload": {"note": cn_payload},
                        "enqueue_narrative": False,
                    },
                )
                assert r_evt.status_code == 429
                assert r_evt.json()["quota_dimension"] == "storage_bytes"

                # Small payload (<= 60 bytes) succeeds; second cumulative push > 60 bytes fails
                small_cn = "中文短记忆测试"  # 21 UTF-8 bytes
                assert len(small_cn.encode()) == 21
                r_ok = client.post(
                    "/v1/spaces/team:a/retain",
                    headers=_headers("tenant_a", "alice", "owner"),
                    json={"content": small_cn, "visibility": "team"},
                )
                assert r_ok.status_code == 202

                # 21 + 45 = 66 > 60 -> blocked
                second_cn = "第二条中文记忆内容累计超过六十字节上限"  # 54 UTF-8 bytes
                r_cum = client.post(
                    "/v1/spaces/team:a/retain",
                    headers=_headers("tenant_a", "alice", "owner"),
                    json={"content": second_cn, "visibility": "team"},
                )
                assert r_cum.status_code == 429
                assert r_cum.json()["quota_dimension"] == "storage_bytes"
                assert r_cum.json()["current"] == 21 + len(second_cn.encode())

                # Tenant B retains oversized Chinese payload cleanly
                r_b = client.post(
                    "/v1/spaces/team:b/retain",
                    headers=_headers("tenant_b", "bob", "owner"),
                    json={"content": cn_payload, "visibility": "team"},
                )
                assert r_b.status_code == 202
            finally:
                client.portal.call(engine.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(engine.aclose())
        asyncio.run(repo.close())


def test_five_operations_usage_ledger_real_upstream_and_fake_fallback_with_filters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All 5 ops record usage_ledger (real estimated=False & Fake estimated=True) + filters."""
    monkeypatch.setattr(app_module.settings, "mode", "personal")
    monkeypatch.setattr(app_module.settings, "api_key", "")

    # Part A: Real upstream ModelRouter + RerankClient via httpx.MockTransport (estimated=False)
    def llm_embed_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/embeddings"):
            payload = json.loads(request.content.decode("utf-8"))
            inputs = payload["input"]
            data = [
                {"index": idx, "embedding": deterministic_embed(txt, 16)}
                for idx, txt in enumerate(inputs)
            ]
            return httpx.Response(
                200,
                json={
                    "model": "BAAI/bge-m3",
                    "data": data,
                    "usage": {"prompt_tokens": 20 * len(inputs), "total_tokens": 20 * len(inputs)},
                },
            )
        payload = json.loads(request.content.decode("utf-8"))
        sys_prompt = payload["messages"][0]["content"]
        if "consolidation" in sys_prompt:
            content = json.dumps(
                {
                    "observations": [
                        {
                            "text": "Team standardized on PostgreSQL 16 and Python 3.12.",
                            "summary_l0": "PostgreSQL 16 + Python 3.12 standard",
                            "parent_indices": [1, 2, 3],
                            "confidence": 0.92,
                        }
                    ]
                }
            )
            usage = {"prompt_tokens": 300, "completion_tokens": 80, "total_tokens": 380}
        elif "question-answering" in sys_prompt:
            content = json.dumps(
                {
                    "answer": "The team uses PostgreSQL 16 and Python 3.12.",
                    "cited_indices": [1],
                    "confidence": 0.95,
                }
            )
            usage = {"prompt_tokens": 250, "completion_tokens": 50, "total_tokens": 300}
        else:
            user_prompt = payload["messages"][1]["content"]
            conv_part = user_prompt.split("conversation:\n", 1)[-1]
            facts = [
                {
                    "text": ln.strip(),
                    "summary_l0": ln.strip()[:60],
                    "fact_type": "world",
                    "uri_subpath": "architecture",
                    "confidence": 0.9,
                }
                for ln in conv_part.splitlines()
                if ln.strip()
            ]
            content = json.dumps(
                {
                    "add": facts,
                    "invalidate_indices": [],
                    "profile_static": [],
                    "profile_dynamic": [],
                }
            )
            usage = {"prompt_tokens": 400, "completion_tokens": 100, "total_tokens": 500}
        return httpx.Response(
            200,
            json={
                "model": "deepseek-chat",
                "choices": [{"message": {"content": content}}],
                "usage": usage,
            },
        )

    def rerank_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        docs = payload["documents"]
        results = [
            {"index": idx, "relevance_score": round(0.95 - idx * 0.05, 4)}
            for idx in range(len(docs))
        ]
        return httpx.Response(
            200,
            json={
                "model": "BAAI/bge-reranker-v2-m3",
                "results": results,
                "usage": {"prompt_tokens": 120, "total_tokens": 120},
            },
        )

    pricing_override = json.dumps(
        {
            "deepseek-chat": {"prompt": 1.0, "completion": 2.0},
            "BAAI/bge-m3": {"prompt": 0.1, "completion": 0.0},
            "BAAI/bge-reranker-v2-m3": {"prompt": 0.5, "completion": 0.0},
        }
    )
    mock_cfg = Settings(
        _env_file=None,
        llm_api_key="sk-mock-llm",
        llm_model="deepseek-chat",
        embedding_api_key="sk-mock-embed",
        embedding_model="BAAI/bge-m3",
        embedding_dim=16,
        enable_rerank=True,
        rerank_base_url="https://rerank.example/v1",
        rerank_api_key="sk-mock-rerank",
        rerank_model="BAAI/bge-reranker-v2-m3",
    )
    real_router = ModelRouter(mock_cfg, transport=httpx.MockTransport(llm_embed_handler))
    real_reranker = RerankClient(mock_cfg, transport=httpx.MockTransport(rerank_handler))
    engine_real, repo_real = _build_engine(
        tmp_path,
        name="usage_real.db",
        router=real_router,
        rerank_client=real_reranker,
        enable_rerank=True,
        model_pricing_json=pricing_override,
        dream_min_facts=3,
    )

    ctx_real = RequestContext(tenant_id="tenant_real", user_id="alice", agent_id="agent-1")
    app.dependency_overrides[get_engine] = lambda: engine_real
    try:
        with TestClient(app, follow_redirects=False) as client:
            client.portal.call(engine_real.start)
            try:
                # 1. Seed 3 facts in team:alpha + 1 fact in team:beta -> extract + embed
                for fact in (
                    "Backend runs on PostgreSQL 16 with pgvector.",
                    "Services are built with Python 3.12 and FastAPI.",
                    "Deployments use zero-subchart Kubernetes Helm charts.",
                ):
                    assert (
                        client.post(
                            "/v1/spaces/team:alpha/retain",
                            headers=_headers("tenant_real", "alice", "owner"),
                            json={"content": fact, "visibility": "team"},
                        ).status_code
                        == 202
                    )
                flushed_alpha = client.portal.call(
                    engine_real.flush_buffer, ctx_real, "team:alpha", "alice"
                )
                assert flushed_alpha == 3

                assert (
                    client.post(
                        "/v1/spaces/team:beta/retain",
                        headers=_headers("tenant_real", "alice", "owner"),
                        json={"content": "Beta space tracks Redis 7 cache.", "visibility": "team"},
                    ).status_code
                    == 202
                )
                flushed_beta = client.portal.call(
                    engine_real.flush_buffer, ctx_real, "team:beta", "alice"
                )
                assert flushed_beta == 1

                # 2. Dream consolidation in team:alpha -> consolidate + embed
                r_dream = client.post(
                    "/v1/spaces/team:alpha/dream",
                    headers=_headers("tenant_real", "alice", "owner"),
                    json={"min_facts": 3},
                )
                assert r_dream.status_code == 200
                assert r_dream.json()["observations_created"] == 1

                # 3. Recall with rerank=True -> embed + rerank
                r_rec = client.post(
                    "/v1/spaces/team:alpha/recall",
                    headers=_headers("tenant_real", "alice", "owner"),
                    json={"query": "PostgreSQL Python", "enable_rerank": True, "top_k": 5},
                )
                assert r_rec.status_code == 200
                assert r_rec.json()["reranked"] is True

                # 4. Reflect -> embed + rerank (optional False) + reflect
                r_ref = client.post(
                    "/v1/spaces/team:alpha/reflect",
                    headers=_headers("tenant_real", "alice", "owner"),
                    json={
                        "query": "What stack does the team use?",
                        "enable_rerank": False,
                        "save_as_observation": False,
                    },
                )
                assert r_ref.status_code == 200
                assert "PostgreSQL 16" in r_ref.json()["answer"]

                # Query full usage summary
                r_usage = client.get(
                    "/v1/tenants/tenant_real/usage",
                    headers=_headers("tenant_real", "admin_r", "admin"),
                )
                assert r_usage.status_code == 200
                summary = r_usage.json()
                assert summary["tenant_id"] == "tenant_real"
                assert summary["estimated_calls"] == 0
                ops = {item["key"]: item for item in summary["by_operation"]}
                assert set(ops.keys()) == {"extract", "consolidate", "reflect", "embed", "rerank"}
                assert ops["extract"]["call_count"] == 2
                assert ops["extract"]["prompt_tokens"] == 800
                assert ops["extract"]["completion_tokens"] == 200
                assert ops["consolidate"]["call_count"] == 1
                assert ops["consolidate"]["total_tokens"] == 380
                assert ops["reflect"]["call_count"] == 1
                assert ops["reflect"]["total_tokens"] == 300
                assert ops["rerank"]["call_count"] == 1
                assert ops["rerank"]["total_tokens"] == 120
                assert ops["embed"]["call_count"] >= 5

                models = {item["key"] for item in summary["by_model"]}
                assert {"deepseek-chat", "BAAI/bge-m3", "BAAI/bge-reranker-v2-m3"} == models
                spaces = {item["key"] for item in summary["by_space"]}
                assert {"team:alpha", "team:beta"} == spaces
                assert len(summary["by_day"]) == 1

                # Verify pricing override arithmetic on rerank: 120 * 0.5 / 1e6 = 0.00006
                assert ops["rerank"]["cost_usd"] == pytest.approx(0.00006, abs=1e-9)
                # Verify live resources & quota fields
                assert summary["current_quota"] is None
                resources = summary["current_resources"]
                assert resources["active_memories"] >= 5
                assert resources["storage_bytes"] > 0
                assert resources["current_month_tokens"] == summary["total_tokens"]
                assert resources["current_month_cost_usd"] == pytest.approx(
                    summary["total_cost_usd"], abs=1e-8
                )

                # Filter by operation=rerank
                r_op = client.get(
                    "/v1/tenants/tenant_real/usage",
                    headers=_headers("tenant_real", "admin_r", "admin"),
                    params={"operation": "rerank"},
                )
                assert r_op.status_code == 200
                assert r_op.json()["total_calls"] == 1
                assert r_op.json()["total_tokens"] == 120

                # Filter by space_id=team:beta
                r_sp = client.get(
                    "/v1/tenants/tenant_real/usage",
                    headers=_headers("tenant_real", "admin_r", "admin"),
                    params={"space_id": "team:beta"},
                )
                assert r_sp.status_code == 200
                assert r_sp.json()["total_calls"] == 2  # 1 extract + 1 embed
                assert {i["key"] for i in r_sp.json()["by_space"]} == {"team:beta"}

                # Filter by time window (future -> 0 calls, spanning now -> all calls)
                now_utc = datetime.now(UTC)
                r_future = client.get(
                    "/v1/tenants/tenant_real/usage",
                    headers=_headers("tenant_real", "admin_r", "admin"),
                    params={"from_ts": (now_utc + timedelta(hours=1)).isoformat()},
                )
                assert r_future.status_code == 200
                assert r_future.json()["total_calls"] == 0

                r_window = client.get(
                    "/v1/tenants/tenant_real/usage",
                    headers=_headers("tenant_real", "admin_r", "admin"),
                    params={
                        "from_ts": (now_utc - timedelta(hours=1)).isoformat(),
                        "to_ts": (now_utc + timedelta(hours=1)).isoformat(),
                    },
                )
                assert r_window.status_code == 200
                assert r_window.json()["total_calls"] == summary["total_calls"]
            finally:
                client.portal.call(engine_real.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(engine_real.aclose())
        asyncio.run(repo_real.close())

    # Part B: FakeModelRouter fallback -> estimated=True across extract/embed/consolidate/reflect
    engine_fake, repo_fake = _build_engine(tmp_path, name="usage_fake.db", dream_min_facts=3)
    ctx_fake = RequestContext(tenant_id="tenant_fake", user_id="alice", agent_id="agent-1")
    app.dependency_overrides[get_engine] = lambda: engine_fake
    try:
        with TestClient(app, follow_redirects=False) as client:
            client.portal.call(engine_fake.start)
            try:
                for fact in ("Alpha uses uv", "Alpha uses ruff", "Alpha uses pytest"):
                    assert (
                        client.post(
                            "/v1/spaces/team:fake/retain",
                            headers=_headers("tenant_fake", "alice", "owner"),
                            json={"content": fact, "visibility": "team"},
                        ).status_code
                        == 202
                    )
                flushed_fake = client.portal.call(
                    engine_fake.flush_buffer, ctx_fake, "team:fake", "alice"
                )
                assert flushed_fake == 3
                assert (
                    client.post(
                        "/v1/spaces/team:fake/dream",
                        headers=_headers("tenant_fake", "alice", "owner"),
                        json={"min_facts": 3},
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        "/v1/spaces/team:fake/reflect",
                        headers=_headers("tenant_fake", "alice", "owner"),
                        json={"query": "What tools does Alpha use?"},
                    ).status_code
                    == 200
                )

                r_fake_usage = client.get(
                    "/v1/tenants/tenant_fake/usage",
                    headers=_headers("tenant_fake", "admin_f", "admin"),
                )
                assert r_fake_usage.status_code == 200
                fake_sum = r_fake_usage.json()
                assert fake_sum["total_calls"] >= 6
                assert fake_sum["estimated_calls"] == fake_sum["total_calls"]
                assert fake_sum["total_tokens"] > 0
                assert fake_sum["total_cost_usd"] > 0.0
                fake_ops = {item["key"] for item in fake_sum["by_operation"]}
                assert {"extract", "embed", "consolidate", "reflect"}.issubset(fake_ops)
            finally:
                client.portal.call(engine_fake.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(engine_fake.aclose())
        asyncio.run(repo_fake.close())


def test_quota_and_usage_endpoints_strict_403_rbac_and_cross_tenant_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only matching-tenant admin may read/write quotas or usage; members & cross-tenant get 403."""
    engine, repo = _build_engine(tmp_path, name="rbac.db")
    monkeypatch.setattr(app_module.settings, "mode", "personal")
    monkeypatch.setattr(app_module.settings, "api_key", "")

    app.dependency_overrides[get_engine] = lambda: engine
    try:
        with TestClient(app, follow_redirects=False) as client:
            client.portal.call(engine.start)
            try:
                # Tenant A admin succeeds
                assert (
                    client.put(
                        "/v1/tenants/tenant_a/quotas",
                        headers=_headers("tenant_a", "admin_a", "admin"),
                        json={"max_qps": 20},
                    ).status_code
                    == 200
                )
                assert (
                    client.get(
                        "/v1/tenants/tenant_a/quotas",
                        headers=_headers("tenant_a", "admin_a", "admin"),
                    ).status_code
                    == 200
                )
                assert (
                    client.get(
                        "/v1/tenants/tenant_a/usage",
                        headers=_headers("tenant_a", "admin_a", "admin"),
                    ).status_code
                    == 200
                )

                # Same-tenant non-admin (member / owner) AND cross-tenant admin MUST get 403
                unauthorized_headers = [
                    _headers("tenant_a", "bob", "member"),
                    _headers("tenant_a", "owner_u", "owner"),
                    _headers("tenant_a", "default_u", None),
                    _headers("tenant_b", "admin_b", "admin"),
                ]
                for hdrs in unauthorized_headers:
                    assert (
                        client.get("/v1/tenants/tenant_a/quotas", headers=hdrs).status_code == 403
                    )
                    assert (
                        client.put(
                            "/v1/tenants/tenant_a/quotas",
                            headers=hdrs,
                            json={"max_qps": 999},
                        ).status_code
                        == 403
                    )
                    assert (
                        client.get("/v1/tenants/tenant_a/usage", headers=hdrs).status_code == 403
                    )
            finally:
                client.portal.call(engine.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(engine.aclose())
        asyncio.run(repo.close())


def test_metrics_endpoint_team_and_personal_auth_prometheus_format_and_zero_pii(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/metrics enforces Team 401/403 & Personal owner/admin RBAC with valid zero-PII Prometheus."""
    now = [3000.0]
    cache = InProcessHotCache(ttl_s=120, _clock=lambda: now[0])
    team_key = "super-secret-team-key"
    engine_team, repo_team = _build_engine(
        tmp_path,
        name="metrics_team.db",
        mode="team",
        api_key=team_key,
        cache=cache,
    )
    monkeypatch.setattr(app_module.settings, "mode", "team")
    monkeypatch.setattr(app_module.settings, "api_key", team_key)

    pii_tenant = "tenant-pii-xyz999"
    pii_user = "alice-secret-user888"
    pii_subject = "subj-pii-777"
    pii_space = "team:secret-space666"

    app.dependency_overrides[get_engine] = lambda: engine_team
    try:
        with TestClient(app, follow_redirects=False) as client:
            client.portal.call(engine_team.start)
            try:
                # 1. Anonymous & invalid key -> 401
                assert client.get("/metrics").status_code == 401
                assert (
                    client.get(
                        "/metrics",
                        headers=_headers(pii_tenant, pii_user, "admin", api_key="wrong-key"),
                    ).status_code
                    == 401
                )

                # 2. Team mode with empty MEMOHUB_API_KEY MUST fail closed (401)
                monkeypatch.setattr(app_module.settings, "api_key", "   ")
                assert (
                    client.get(
                        "/metrics",
                        headers=_headers(pii_tenant, pii_user, "admin"),
                    ).status_code
                    == 401
                )
                monkeypatch.setattr(app_module.settings, "api_key", team_key)

                # 3. Authenticated non-admin member & owner -> 403
                assert (
                    client.get(
                        "/metrics",
                        headers=_headers(pii_tenant, pii_user, "member", api_key=team_key),
                    ).status_code
                    == 403
                )
                assert (
                    client.get(
                        "/metrics",
                        headers=_headers(pii_tenant, pii_user, "owner", api_key=team_key),
                    ).status_code
                    == 403
                )

                # 4. Generate activity with PII identifiers: retain, flush, recall, 429, erasure
                assert (
                    client.put(
                        f"/v1/tenants/{pii_tenant}/quotas",
                        headers=_headers(pii_tenant, pii_user, "admin", api_key=team_key),
                        json={"max_qps": 2},
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        f"/v1/spaces/{pii_space}/retain",
                        headers=_headers(pii_tenant, pii_user, "admin", api_key=team_key),
                        json={
                            "content": "Sensitive subject memory content",
                            "subject_id": pii_subject,
                            "visibility": "team",
                        },
                    ).status_code
                    == 202
                )
                assert (
                    client.post(
                        f"/v1/spaces/{pii_space}/recall",
                        headers=_headers(pii_tenant, pii_user, "admin", api_key=team_key),
                        json={"query": "Sensitive"},
                    ).status_code
                    == 200
                )
                # 3rd QPS call -> 429 quota rejection
                assert (
                    client.post(
                        f"/v1/spaces/{pii_space}/recall",
                        headers=_headers(pii_tenant, pii_user, "admin", api_key=team_key),
                        json={"query": "Rejected"},
                    ).status_code
                    == 429
                )
                # Execute RTBF erasure (never blocked by QPS)
                r_erase = client.post(
                    f"/v1/subjects/{pii_subject}/erasure",
                    headers=_headers(pii_tenant, pii_user, "admin", api_key=team_key),
                    json={"dry_run": False, "reason": "user request"},
                )
                assert r_erase.status_code == 200

                # 5. Authenticated admin -> 200 valid Prometheus 0.0.4 with strictly ZERO PII
                r_metrics = client.get(
                    "/metrics",
                    headers=_headers(pii_tenant, pii_user, "admin", api_key=team_key),
                )
                assert r_metrics.status_code == 200
                assert r_metrics.headers["content-type"].startswith("text/plain; version=0.0.4")
                body = r_metrics.text
                assert "# HELP memohub_http_requests_total" in body
                assert "# TYPE memohub_http_requests_total counter" in body
                assert "# TYPE memohub_http_request_duration_seconds histogram" in body
                assert "# TYPE memohub_model_calls_total counter" in body
                assert 'memohub_quota_rejections_total{dimension="qps"} 1' in body
                assert 'memohub_erasure_requests_total{status="completed"} 1' in body
                assert (
                    'memohub_cache_events_total{kind="tenant_quota",result="invalidate"} 1' in body
                )
                assert 'memohub_cache_events_total{kind="profile",result="miss"}' in body
                assert "memohub_http_request_duration_seconds_bucket{" in body

                # Validate Prometheus 0.0.4 syntax on every sample line
                for line in body.splitlines():
                    if not line or line.startswith("# "):
                        continue
                    assert _PROM_SAMPLE_RE.match(line), f"Invalid Prometheus line: {line!r}"

                # Zero PII anywhere in metrics exposition
                for forbidden in (
                    pii_tenant,
                    pii_user,
                    pii_subject,
                    pii_space,
                    "tenant_id=",
                    "user_id=",
                    "subject_id=",
                    "space_id=",
                ):
                    assert forbidden not in body, f"PII leaked into /metrics: {forbidden!r}"
            finally:
                client.portal.call(engine_team.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(engine_team.aclose())
        asyncio.run(repo_team.close())

    # Personal mode: owner/admin -> 200, member -> 403
    engine_personal, repo_personal = _build_engine(
        tmp_path,
        name="metrics_personal.db",
        mode="personal",
        api_key="",
    )
    monkeypatch.setattr(app_module.settings, "mode", "personal")
    monkeypatch.setattr(app_module.settings, "api_key", "")
    app.dependency_overrides[get_engine] = lambda: engine_personal
    try:
        with TestClient(app, follow_redirects=False) as client:
            client.portal.call(engine_personal.start)
            try:
                assert client.get("/metrics").status_code == 200
                assert (
                    client.get(
                        "/metrics",
                        headers=_headers("local", "owner", "owner"),
                    ).status_code
                    == 200
                )
                assert (
                    client.get(
                        "/metrics",
                        headers=_headers("local", "owner", "admin"),
                    ).status_code
                    == 200
                )
                assert (
                    client.get(
                        "/metrics",
                        headers=_headers("local", "guest", "member"),
                    ).status_code
                    == 403
                )
            finally:
                client.portal.call(engine_personal.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(engine_personal.aclose())
        asyncio.run(repo_personal.close())


def test_direct_engine_retain_quota_exceeded_raises_before_source_write(tmp_path: Path) -> None:
    """Sanity check: MemoHubEngine.retain raises QuotaExceededError with zero DB rows created."""
    engine, repo = _build_engine(tmp_path, name="direct_retain.db")

    async def _run() -> None:
        admin_ctx = RequestContext(
            tenant_id="t_direct", user_id="admin", agent_id="a1", roles=["admin"]
        )
        await engine.update_tenant_quota(
            admin_ctx,
            "t_direct",
            app_module.TenantQuotaUpdateRequest(max_storage_bytes=10),
        )
        with pytest.raises(QuotaExceededError) as exc_info:
            await engine.retain(
                admin_ctx,
                "team:direct",
                RetainRequest(content="more than ten bytes payload", visibility="team"),
            )
        assert exc_info.value.dimension == "storage_bytes"
        resources = await repo.get_tenant_resource_usage(
            "t_direct", month_start=datetime(2020, 1, 1, tzinfo=UTC)
        )
        assert resources.storage_bytes == 0

    try:
        asyncio.run(_run())
    finally:
        asyncio.run(engine.aclose())
        asyncio.run(repo.close())

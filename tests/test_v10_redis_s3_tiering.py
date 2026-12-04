"""Wave-2 E2E TDD suite for v1.0-M1: Redis hot cache, distributed locks, KMS & S3 archive."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import memohub.api.app as app_module
from memohub.api.app import app, get_engine, get_request_context
from memohub.config import Settings
from memohub.core.cache_lock import (
    RedisDistributedLock,
    RedisHotCache,
    build_cache_and_lock,
)
from memohub.core.cold_archive import (
    ARCHIVE_CIPHERTEXT_MAGIC,
    S3CompatibleArchiveBackend,
)
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.kms import (
    HttpKmsProvider,
    KmsProvider,
    LocalMasterKeyProvider,
    build_dek_aad,
)
from memohub.core.uri_projector import UriProjector
from memohub.eval_runner import _count_erasure_residue
from memohub.exceptions import ArchiveIntegrityError, CryptoShreddedError
from memohub.models import (
    AclGrantRequest,
    AclPermission,
    ArchiveRequest,
    DreamRequest,
    ExtractedFact,
    ExtractionResult,
    FactType,
    ProfileUpdateRequest,
    RecallRequest,
    ReflectRequest,
    RequestContext,
    RetainRequest,
    ReviewKind,
    ReviewPolicy,
    ReviewSubmitRequest,
    SpaceConfigUpdateRequest,
    SpaceKind,
    SpaceRecord,
    SubjectKeyRecord,
    SubjectKeyStatus,
    UriTier,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter
from tests.test_cache_lock import FakeAsyncRedis
from tests.test_kms_and_s3 import _verify_aws_sigv4
from tests.test_week2_acceptance import _header_request_context

_TEST_MASTER_HEX = "0123456789abcdef" * 4
_TEST_S3_ACCESS_KEY = "AKIA_M1_E2E_KEY"
_TEST_S3_SECRET_KEY = "SUPER_SECRET_M1_E2E_S3_KEY"
_TEST_S3_BUCKET = "memohub-m1-e2e"
_TEST_S3_ENDPOINT = "http://127.0.0.1:9000"
_TEST_S3_REGION = "us-east-1"


def _make_inmemory_s3_transport(
    bucket: str = _TEST_S3_BUCKET,
    *,
    access_key: str = _TEST_S3_ACCESS_KEY,
    secret_key: str = _TEST_S3_SECRET_KEY,
    region: str = _TEST_S3_REGION,
    on_put: Any | None = None,
) -> tuple[dict[str, bytes], list[tuple[str, str]], httpx.MockTransport]:
    """Build an in-memory S3 MockTransport that verifies AWS SigV4 on every request."""
    store: dict[str, bytes] = {}
    calls: list[tuple[str, str]] = []
    prefix = f"/{bucket}/"

    async def _handler(request: httpx.Request) -> httpx.Response:
        _verify_aws_sigv4(
            request,
            access_key=access_key,
            secret_key=secret_key,
            region=region,
        )
        assert request.url.path.startswith(prefix), f"Unexpected S3 path: {request.url.path}"
        key = request.url.path[len(prefix) :]
        calls.append((request.method.upper(), key))
        if request.method == "PUT":
            if on_put is not None:
                await on_put(key, bytes(request.content))
            store[key] = bytes(request.content)
            return httpx.Response(200)
        if request.method == "HEAD":
            return httpx.Response(200 if key in store else 404)
        if request.method == "GET":
            if key not in store:
                return httpx.Response(404, text="NoSuchKey")
            return httpx.Response(200, content=store[key])
        if request.method == "DELETE":
            if key not in store:
                return httpx.Response(404)
            del store[key]
            return httpx.Response(204)
        return httpx.Response(405)

    return store, calls, httpx.MockTransport(_handler)


def _make_http_kms_provider() -> HttpKmsProvider:
    """Build an HttpKmsProvider backed by an in-memory MockTransport KMS server."""
    delegate = LocalMasterKeyProvider(_TEST_MASTER_HEX, kek_id="http-hsm-kek-1")
    token = "kms-e2e-bearer-token-42"

    async def _kms_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == f"Bearer {token}"
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/wrap"):
            dek = base64.b64decode(body["plaintext_dek_b64"])
            expected_aad = base64.b64encode(
                build_dek_aad(body["tenant_id"], body["subject_id_hash"], body["key_id"])
            ).decode("ascii")
            assert body["aad_b64"] == expected_aad
            wrapped, nonce = await delegate.wrap_dek(
                dek,
                tenant_id=body["tenant_id"],
                subject_id_hash=body["subject_id_hash"],
                key_id=body["key_id"],
            )
            return httpx.Response(200, json={"wrapped_dek": wrapped, "dek_nonce": nonce})
        if request.url.path.endswith("/unwrap"):
            rec = SubjectKeyRecord(
                id=body["key_id"],
                tenant_id=body["tenant_id"],
                subject_id_hash=body["subject_id_hash"],
                kms_provider="http",
                kek_id=body["kek_id"],
                wrapped_dek=body["wrapped_dek"],
                dek_nonce=body["dek_nonce"],
            )
            plain = await delegate.unwrap_dek(rec)
            return httpx.Response(
                200,
                json={"plaintext_dek_b64": base64.b64encode(plain).decode("ascii")},
            )
        return httpx.Response(404)

    return HttpKmsProvider(
        "http://127.0.0.1:8443/kms",
        token=token,
        kek_id="http-hsm-kek-1",
        transport=httpx.MockTransport(_kms_handler),
    )


def _profile_merging_extractor(
    text: str, existing_indexed: list[tuple[int, str]]
) -> ExtractionResult:
    del existing_indexed
    facts: list[ExtractedFact] = []
    static: list[str] = []
    dynamic: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        facts.append(
            ExtractedFact(
                text=line,
                summary_l0=line[:80],
                fact_type=FactType.EXPERIENCE,
                uri_subpath="notes",
                confidence=0.92,
            )
        )
        if "PROFILE_STATIC:" in line:
            static.append(line.split("PROFILE_STATIC:", 1)[1].strip())
        if "PROFILE_DYNAMIC:" in line:
            dynamic.append(line.split("PROFILE_DYNAMIC:", 1)[1].strip())
    return ExtractionResult(add=facts, profile_static=static, profile_dynamic=dynamic)


# ---------------------------------------------------------------------------
# 1. ACL-Safe Profile Hot Cache Hit Speedup, Private Isolation & Invalidation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_profile_hot_cache_hit_speedup_private_isolation_and_full_invalidation_matrix(
    tmp_path: Path,
) -> None:
    """Verify profile hot-cache hits across all read paths, private ACL isolation, & mutations."""
    export_dir = tmp_path / "md"
    cfg = Settings(
        _env_file=None,
        mode="personal",
        embedding_dim=16,
        buffer_turns=10,
        enable_redis=True,
        redis_url="redis://127.0.0.1:6379/0",
        redis_cache_ttl_s=120,
        md_export_dir=str(export_dir),
        enable_md_projection=True,
    )
    repo = SqliteRepository(str(tmp_path / "cache_e2e.db"), embedding_dim=16)
    await repo.init_schema()
    fake_redis = FakeAsyncRedis()
    cache, lock = build_cache_and_lock(cfg, redis_client=fake_redis)
    assert isinstance(cache, RedisHotCache)
    assert isinstance(lock, RedisDistributedLock)

    profile_db_calls: list[tuple[str, str, str, str]] = []
    orig_get_profile = repo.get_profile

    async def _spy_get_profile(ctx: RequestContext, space_id: str, subject_id: str) -> Any:
        profile_db_calls.append((ctx.tenant_id, ctx.user_id, space_id, subject_id))
        return await orig_get_profile(ctx, space_id, subject_id)

    repo.get_profile = _spy_get_profile  # type: ignore[method-assign]

    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16, extractor=_profile_merging_extractor),
        projector=UriProjector(str(export_dir), enable_local_md=True),
        cache=cache,
        lock=lock,
    )

    alice = RequestContext(tenant_id="t_cache", user_id="alice", agent_id="claude", roles=["owner"])
    admin = RequestContext(tenant_id="t_cache", user_id="admin", agent_id="claude", roles=["admin"])
    bob = RequestContext(tenant_id="t_cache", user_id="bob", agent_id="claude", roles=["member"])
    other_tenant_alice = RequestContext(
        tenant_id="t_other", user_id="alice", agent_id="claude", roles=["owner"]
    )

    try:
        await engine.start()

        # Seed Alice's personal profile
        await repo.ensure_space(
            alice,
            SpaceRecord(
                id="personal:alice",
                tenant_id="t_cache",
                kind=SpaceKind.PERSONAL,
                owner_id="alice",
                default_visibility=Visibility.PRIVATE,
            ),
        )
        await engine.update_profile(
            alice,
            "personal:alice",
            "alice",
            ProfileUpdateRequest(
                static_facts=["ALICE_PRIVATE_SECRET_FACT"],
                dynamic_context=["Initial task"],
                merge=False,
            ),
        )

        # 1st read populates cache (1 DB call); subsequent reads across 5 read paths = 0 DB calls
        profile_db_calls.clear()
        p1 = await engine.get_profile(alice, "personal:alice", "alice")
        assert p1.static_facts == ["ALICE_PRIVATE_SECRET_FACT"]
        assert len(profile_db_calls) == 1

        p2 = await engine.get_profile(alice, "personal:alice", "alice")
        assert p2.static_facts == ["ALICE_PRIVATE_SECRET_FACT"]
        recall_resp = await engine.recall(
            alice, "personal:alice", RecallRequest(query="task", top_k=0, include_profile=True)
        )
        assert recall_resp.profile is not None
        assert recall_resp.profile.static_facts == ["ALICE_PRIVATE_SECRET_FACT"]
        uri_nodes = await engine.list_uri(alice, "personal:alice", "mem://personal/alice/profile/")
        assert any(n.uri.endswith("persona.md") for n in uri_nodes)
        profile_md = await engine.browse_uri(
            alice,
            "personal:alice",
            "mem://personal/alice/profile/persona.md",
            UriTier.L2,
        )
        assert "ALICE_PRIVATE_SECRET_FACT" in profile_md
        reflect_resp = await engine.reflect(
            alice,
            "personal:alice",
            ReflectRequest(query="What are Alice's facts?", max_hops=1, include_profile=True),
        )
        assert reflect_resp.evidence_count >= 1
        assert len(profile_db_calls) == 1, (
            f"Expected 1 DB call (all cache hits), got {profile_db_calls}"
        )

        # Same-tenant admin, bob, and other-tenant alice MUST NEVER read Alice's private profile
        for unauthorized in (admin, bob, other_tenant_alice):
            unauth_prof = await engine.get_profile(unauthorized, "personal:alice", "alice")
            assert unauth_prof.static_facts == []
            assert unauth_prof.dynamic_context == []
            unauth_md = await engine.browse_uri(
                unauthorized,
                "personal:alice",
                "mem://personal/alice/profile/persona.md",
                UriTier.L2,
            )
            assert "ALICE_PRIVATE_SECRET_FACT" not in unauth_md

        # Mutation 1: update_profile immediately invalidates cache
        await engine.update_profile(
            alice,
            "personal:alice",
            "alice",
            ProfileUpdateRequest(dynamic_context=["Updated via API"], merge=True),
        )
        profile_db_calls.clear()
        p_updated = await engine.get_profile(alice, "personal:alice", "alice")
        assert "Updated via API" in p_updated.dynamic_context
        assert len(profile_db_calls) == 1

        # Mutation 2: sync_from_personal_md immediately invalidates cache
        persona_file = export_dir / "personal" / "alice" / "persona.md"
        assert persona_file.is_file()
        persona_text = persona_file.read_text(encoding="utf-8")
        persona_file.write_text(
            persona_text.replace("Updated via API", "Edited in Markdown"),
            encoding="utf-8",
        )
        await engine.sync_from_personal_md(alice, "personal:alice", "alice")
        profile_db_calls.clear()
        p_md = await engine.get_profile(alice, "personal:alice", "alice")
        assert "Edited in Markdown" in p_md.dynamic_context
        assert len(profile_db_calls) == 1

        # Mutation 3: ExtractionBufferWorker profile merge immediately invalidates cache
        await engine.retain(
            alice,
            "personal:alice",
            RetainRequest(
                content="PROFILE_DYNAMIC: Merged by buffer worker",
                visibility=Visibility.PRIVATE,
            ),
        )
        await engine.flush_buffer(alice, "personal:alice", "alice")
        profile_db_calls.clear()
        p_buf = await engine.get_profile(alice, "personal:alice", "alice")
        assert "Merged by buffer worker" in p_buf.dynamic_context
        assert len(profile_db_calls) == 1

        # Shared team invalidations: grant_acl, update_space_config, approve/retract review
        await repo.ensure_space(
            admin,
            SpaceRecord(
                id="team:cache_ops",
                tenant_id="t_cache",
                kind=SpaceKind.TEAM,
                owner_id="admin",
                default_visibility=Visibility.TEAM,
            ),
        )
        await engine.grant_acl(
            admin,
            "team:cache_ops",
            AclGrantRequest(principal_id="alice", permission=AclPermission.WRITE),
        )
        await engine.update_profile(
            alice,
            "team:cache_ops",
            "alice",
            ProfileUpdateRequest(static_facts=["Team profile fact"], merge=False),
        )

        # Warm team profile cache (1 DB call, 2nd call hits cache)
        profile_db_calls.clear()
        assert (await engine.get_profile(alice, "team:cache_ops", "alice")).static_facts == [
            "Team profile fact"
        ]
        assert (await engine.get_profile(alice, "team:cache_ops", "alice")).static_facts == [
            "Team profile fact"
        ]
        assert len(profile_db_calls) == 1

        # Mutation 4: grant_acl invalidates team:cache_ops
        await engine.grant_acl(
            admin,
            "team:cache_ops",
            AclGrantRequest(principal_id="bob", permission=AclPermission.READ),
        )
        profile_db_calls.clear()
        await engine.get_profile(alice, "team:cache_ops", "alice")
        assert len(profile_db_calls) == 1

        # Mutation 5: update_space_config invalidates team:cache_ops
        await engine.update_space_config(
            admin,
            "team:cache_ops",
            SpaceConfigUpdateRequest(review_policy=ReviewPolicy.TEAM_AND_RESTRICTED),
        )
        profile_db_calls.clear()
        await engine.get_profile(alice, "team:cache_ops", "alice")
        assert len(profile_db_calls) == 1

        # Mutation 6 & 7: approve_review and retract_review invalidate team:cache_ops
        rev = await engine.submit_review(
            alice,
            "team:cache_ops",
            ReviewSubmitRequest(
                kind=ReviewKind.MEMORY_ITEM,
                visibility=Visibility.TEAM,
                payload={"text": "Shared team convention for cache test"},
            ),
        )
        # Warm cache before approve
        assert await engine.get_profile(alice, "team:cache_ops", "alice") is not None
        await engine.approve_review(admin, "team:cache_ops", rev.id, reason="ok")
        profile_db_calls.clear()
        await engine.get_profile(alice, "team:cache_ops", "alice")
        assert len(profile_db_calls) == 1

        # Warm cache before retract
        await engine.get_profile(alice, "team:cache_ops", "alice")
        assert len(profile_db_calls) == 1
        await engine.retract_review(admin, "team:cache_ops", rev.id, reason="undo")
        profile_db_calls.clear()
        await engine.get_profile(alice, "team:cache_ops", "alice")
        assert len(profile_db_calls) == 1

        # Mutation 8: erase_subject (scoped team:cache_ops keeps personal:alice warm;
        # then space_id=None wipes ALL Alice cache keys across spaces)
        await engine.get_profile(alice, "personal:alice", "alice")
        await engine.erase_subject(alice, "team:cache_ops", "alice")
        profile_db_calls.clear()
        # team:cache_ops must miss cache -> hit DB -> return empty profile
        erased_team = await engine.get_profile(alice, "team:cache_ops", "alice")
        assert erased_team.static_facts == []
        assert len(profile_db_calls) == 1
        # personal:alice stayed warm (0 extra DB calls)
        still_warm = await engine.get_profile(alice, "personal:alice", "alice")
        assert still_warm.static_facts == ["ALICE_PRIVATE_SECRET_FACT"]
        assert len(profile_db_calls) == 1

        # Full erase (space_id=None) evicts personal:alice cache keys completely
        await engine.erase_subject(alice, None, "alice")
        assert not [k for k in fake_redis._store if "alice" in k]
        profile_db_calls.clear()
        after_full_erase = await engine.get_profile(alice, "personal:alice", "alice")
        assert after_full_erase.static_facts == []
        assert len(profile_db_calls) == 1
    finally:
        await engine.stop()
        await engine.aclose()
        await repo.close()


# ---------------------------------------------------------------------------
# 2. Multi-Worker Distributed Lock Mutual Exclusion (Buffer, Dream, Archive)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_worker_distributed_lock_mutual_exclusion(tmp_path: Path) -> None:
    """Two independent engines sharing one Redis lock serialize Buffer, Dream, and Archive."""
    repo = SqliteRepository(str(tmp_path / "dist_lock.db"), embedding_dim=16)
    await repo.init_schema()
    fake_redis = FakeAsyncRedis()
    s3_store, _s3_calls, s3_transport = _make_inmemory_s3_transport()

    events: list[str] = []
    extract_entered = asyncio.Event()
    extract_release = asyncio.Event()
    dream_entered = asyncio.Event()
    dream_release = asyncio.Event()
    archive_entered = asyncio.Event()
    archive_release = asyncio.Event()

    class _CoordinatedRouter(FakeModelRouter):
        def __init__(self, label: str) -> None:
            super().__init__(dim=16)
            self._label = label

        async def extract_facts_and_profile(
            self,
            text: str,
            existing_indexed: list[tuple[int, str]],
            reference_time: Any | None = None,
        ) -> ExtractionResult:
            events.append(f"extract_{self._label}_enter")
            if self._label == "w1":
                extract_entered.set()
                await extract_release.wait()
            res = await super().extract_facts_and_profile(
                text, existing_indexed, reference_time=reference_time
            )
            events.append(f"extract_{self._label}_exit")
            return res

        async def consolidate(
            self,
            indexed_facts: list[tuple[int, str]],
            existing_observations: list[str] | None = None,
        ) -> Any:
            events.append(f"dream_{self._label}_enter")
            if self._label == "w1":
                dream_entered.set()
                await dream_release.wait()
            res = await super().consolidate(
                indexed_facts, existing_observations=existing_observations
            )
            events.append(f"dream_{self._label}_exit")
            return res

    async def _slow_put(key: str, data: bytes) -> None:
        del key, data
        if not archive_entered.is_set():
            events.append("archive_w1_put_enter")
            archive_entered.set()
            await archive_release.wait()
            events.append("archive_w1_put_exit")

    s3_store_slow, _s3_calls_slow, s3_transport_slow = _make_inmemory_s3_transport(on_put=_slow_put)
    # Share backing dict between worker 1 (slow put) and worker 2 (normal put)
    s3_store_slow.update(s3_store)

    def _build_worker_engine(label: str, transport: httpx.AsyncBaseTransport) -> MemoHubEngine:
        cfg = Settings(
            _env_file=None,
            mode="personal",
            embedding_dim=16,
            buffer_turns=20,
            enable_redis=True,
            redis_url="redis://127.0.0.1:6379/0",
            enable_archive=True,
            kms_provider="local",
            kms_master_key=_TEST_MASTER_HEX,
            archive_s3_endpoint=_TEST_S3_ENDPOINT,
            archive_s3_bucket=_TEST_S3_BUCKET,
            archive_s3_access_key=_TEST_S3_ACCESS_KEY,
            archive_s3_secret_key=_TEST_S3_SECRET_KEY,
            enable_md_projection=False,
        )
        c, lk = build_cache_and_lock(cfg, redis_client=fake_redis)
        return MemoHubEngine(
            cfg=cfg,
            repo=repo,
            guard=WriteGuard(block_prompt_injection=True),
            router=_CoordinatedRouter(label),
            projector=UriProjector(str(tmp_path / f"md_{label}"), enable_local_md=False),
            cache=c,
            lock=lk,
            kms=LocalMasterKeyProvider(_TEST_MASTER_HEX, kek_id="master-v1"),
            archive=S3CompatibleArchiveBackend(
                endpoint=_TEST_S3_ENDPOINT,
                bucket=_TEST_S3_BUCKET,
                access_key=_TEST_S3_ACCESS_KEY,
                secret_key=_TEST_S3_SECRET_KEY,
                region=_TEST_S3_REGION,
                path_style=True,
                transport=transport,
            ),
        )

    e1 = _build_worker_engine("w1", s3_transport_slow)
    e2 = _build_worker_engine("w2", s3_transport)
    alice = RequestContext(tenant_id="t_lock", user_id="alice", agent_id="claude", roles=["owner"])
    space_id = "personal:alice"

    try:
        await e1.start()
        await e2.start()

        # 1. BufferWorker lock serialization across 2 engines
        for idx in (1, 2, 3):
            await e1.retain(
                alice,
                space_id,
                RetainRequest(
                    content=f"Fact number {idx}: Alice uses Python and uv for MemoHub.",
                    visibility=Visibility.PRIVATE,
                ),
            )
        t_buf1 = asyncio.create_task(e1.flush_buffer(alice, space_id, "alice"))
        await extract_entered.wait()
        t_buf2 = asyncio.create_task(e2.flush_buffer(alice, space_id, "alice"))
        await asyncio.sleep(0.05)
        assert not t_buf2.done(), "Worker 2 flush MUST block on Redis distributed lock"
        extract_release.set()
        w1_written, w2_written = await asyncio.gather(t_buf1, t_buf2)
        assert w1_written >= 3
        assert w2_written == 0
        assert events[:2] == ["extract_w1_enter", "extract_w1_exit"]

        # 2. DreamWorker lock serialization across 2 engines
        events.clear()
        t_dream1 = asyncio.create_task(e1.run_dream(alice, space_id, DreamRequest(min_facts=2)))
        await dream_entered.wait()
        t_dream2 = asyncio.create_task(e2.run_dream(alice, space_id, DreamRequest(min_facts=2)))
        await asyncio.sleep(0.05)
        assert not t_dream2.done(), "Worker 2 dream MUST block on Redis distributed lock"
        dream_release.set()
        d1, d2 = await asyncio.gather(t_dream1, t_dream2)
        assert d1.observations_created == 1
        assert d2.observations_created == 0
        assert d2.skipped_buckets >= 1
        assert events == ["dream_w1_enter", "dream_w1_exit"]

        # 3. Archive lock serialization across 2 engines
        events.clear()
        t_arch1 = asyncio.create_task(
            e1.archive_space_sources(alice, space_id, ArchiveRequest(older_than_days=0))
        )
        await archive_entered.wait()
        t_arch2 = asyncio.create_task(
            e2.archive_space_sources(alice, space_id, ArchiveRequest(older_than_days=0))
        )
        await asyncio.sleep(0.05)
        assert not t_arch2.done(), "Worker 2 archive MUST block on Redis distributed lock"
        archive_release.set()
        a1, a2 = await asyncio.gather(t_arch1, t_arch2)
        assert a1.archived_count == 3
        assert a2.scanned_sources == 0
        assert a2.archived_count == 0
        assert events == ["archive_w1_put_enter", "archive_w1_put_exit"]
    finally:
        await e1.stop()
        await e2.stop()
        await e1.aclose()
        await e2.aclose()
        await repo.close()


# ---------------------------------------------------------------------------
# 3. End-to-End S3 SigV4 Archive, All-Path Rehydration, Tamper & Crypto-Shred
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kms_mode", ["local", "http"])
def test_end_to_end_s3_sigv4_cold_archive_rehydration_tamper_and_crypto_shred(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kms_mode: str,
) -> None:
    """Full HTTP E2E: archive 403/200, DB slimming, MD5 dedup, 5-path L2 rehydration, 502, 410."""
    monkeypatch.setattr(app_module.settings, "mode", "personal")
    monkeypatch.setattr(app_module.settings, "api_key", "")

    db_path = tmp_path / f"e2e_{kms_mode}.db"
    export_dir = tmp_path / f"md_{kms_mode}"
    repo = SqliteRepository(str(db_path), embedding_dim=16)
    asyncio.run(repo.init_schema())
    fake_redis = FakeAsyncRedis()
    s3_store, s3_calls, s3_transport = _make_inmemory_s3_transport()

    cfg = Settings(
        _env_file=None,
        mode="personal",
        embedding_dim=16,
        buffer_turns=20,
        enable_redis=True,
        redis_url="redis://127.0.0.1:6379/0",
        enable_archive=True,
        kms_provider=kms_mode,
        kms_master_key=_TEST_MASTER_HEX if kms_mode == "local" else "",
        kms_http_url="http://127.0.0.1:8443/kms" if kms_mode == "http" else "",
        kms_http_token="kms-e2e-bearer-token-42" if kms_mode == "http" else "",
        archive_s3_endpoint=_TEST_S3_ENDPOINT,
        archive_s3_bucket=_TEST_S3_BUCKET,
        archive_s3_access_key=_TEST_S3_ACCESS_KEY,
        archive_s3_secret_key=_TEST_S3_SECRET_KEY,
        archive_s3_region=_TEST_S3_REGION,
        archive_s3_path_style=True,
        md_export_dir=str(export_dir),
        enable_md_projection=True,
    )
    cache, lock = build_cache_and_lock(cfg, redis_client=fake_redis)
    kms_provider: KmsProvider = (
        LocalMasterKeyProvider(_TEST_MASTER_HEX, kek_id="master-v1")
        if kms_mode == "local"
        else _make_http_kms_provider()
    )
    archive_backend = S3CompatibleArchiveBackend(
        endpoint=_TEST_S3_ENDPOINT,
        bucket=_TEST_S3_BUCKET,
        access_key=_TEST_S3_ACCESS_KEY,
        secret_key=_TEST_S3_SECRET_KEY,
        region=_TEST_S3_REGION,
        path_style=True,
        transport=s3_transport,
    )
    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16),
        projector=UriProjector(str(export_dir), enable_local_md=True),
        cache=cache,
        lock=lock,
        kms=kms_provider,
        archive=archive_backend,
    )

    alice_headers = {
        "X-Tenant-Id": "t_arch",
        "X-User-Id": "alice",
        "X-Agent-Id": "claude",
        "X-Roles": "owner",
    }
    bob_headers = {
        "X-Tenant-Id": "t_arch",
        "X-User-Id": "bob",
        "X-Agent-Id": "claude",
        "X-Roles": "member",
    }
    admin_headers = {
        "X-Tenant-Id": "t_arch",
        "X-User-Id": "boss",
        "X-Agent-Id": "claude",
        "X-Roles": "admin",
    }
    alice_ctx = RequestContext(
        tenant_id="t_arch", user_id="alice", agent_id="claude", roles=["owner"]
    )
    bob_ctx = RequestContext(tenant_id="t_arch", user_id="bob", agent_id="claude", roles=["member"])
    admin_ctx = RequestContext(
        tenant_id="t_arch", user_id="boss", agent_id="claude", roles=["admin"]
    )

    normal_team_text = (
        "MemoHub v1.0 架构决议：采用 AES-256-GCM 密文冷归档并保持 DB 为唯一真相源。"
    )
    oversized_log = "BUILD_LOG_START_MARKER\n" + (
        "TRACE line: pgvector FORCE RLS verification step ok.\n" * 200
    ) + "BUILD_LOG_END_MARKER"
    assert len(oversized_log) > 8000
    bob_team_text = "Bob 的对照团队记忆：保持 PostgreSQL 16 主库高可用。"

    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context
    try:
        with TestClient(app) as client:
            client.portal.call(engine.start)
            try:
                # Seed spaces & ACL
                client.portal.call(
                    repo.ensure_space,
                    admin_ctx,
                    SpaceRecord(
                        id="team:vault",
                        tenant_id="t_arch",
                        kind=SpaceKind.TEAM,
                        owner_id="boss",
                        default_visibility=Visibility.TEAM,
                    ),
                )
                for member in ("alice", "bob"):
                    acl_resp = client.post(
                        "/v1/spaces/team:vault/acl",
                        headers=admin_headers,
                        json={"principal_id": member, "permission": "write"},
                    )
                    assert acl_resp.status_code == 200

                # Check enable_archive=False still returns 403 for non-admin and 200 for admin
                engine.cfg.enable_archive = False
                assert (
                    client.post(
                        "/v1/spaces/team:vault/archive",
                        headers=bob_headers,
                        json={"older_than_days": 0},
                    ).status_code
                    == 403
                )
                disabled_resp = client.post(
                    "/v1/spaces/team:vault/archive",
                    headers=admin_headers,
                    json={"older_than_days": 0},
                )
                assert disabled_resp.status_code == 200
                assert disabled_resp.json()["archive_enabled"] is False
                engine.cfg.enable_archive = True

                # Retain normal + oversized tool_log in team & personal spaces, plus Bob control
                r_alice_team = client.post(
                    "/v1/spaces/team:vault/retain",
                    headers=alice_headers,
                    json={"content": normal_team_text, "visibility": "team"},
                )
                assert r_alice_team.status_code == 202
                alice_team_src_id = r_alice_team.json()["source_id"]

                r_alice_log = client.post(
                    "/v1/spaces/team:vault/retain",
                    headers=alice_headers,
                    json={"content": oversized_log, "kind": "tool_log", "visibility": "team"},
                )
                assert r_alice_log.status_code == 202
                alice_team_log_src_id = r_alice_log.json()["source_id"]

                r_bob_team = client.post(
                    "/v1/spaces/team:vault/retain",
                    headers=bob_headers,
                    json={"content": bob_team_text, "visibility": "team"},
                )
                assert r_bob_team.status_code == 202

                r_alice_personal_log = client.post(
                    "/v1/spaces/personal:alice/retain",
                    headers=alice_headers,
                    json={
                        "content": oversized_log,
                        "kind": "tool_log",
                        "visibility": "private",
                    },
                )
                assert r_alice_personal_log.status_code == 202
                alice_personal_log_src_id = r_alice_personal_log.json()["source_id"]

                assert (
                    client.portal.call(engine.flush_buffer, alice_ctx, "team:vault", "alice") >= 2
                )
                assert client.portal.call(engine.flush_buffer, bob_ctx, "team:vault", "bob") >= 1
                assert (
                    client.portal.call(engine.flush_buffer, alice_ctx, "personal:alice", "alice")
                    >= 1
                )

                # Warm Alice's profile cache in both spaces to verify erasure cache eviction later
                assert (
                    client.put(
                        "/v1/spaces/team:vault/profile/alice",
                        headers=alice_headers,
                        json={"static_facts": ["Alice team cache fact"], "merge": False},
                    ).status_code
                    == 200
                )
                assert (
                    client.get(
                        "/v1/spaces/team:vault/profile/alice", headers=alice_headers
                    ).status_code
                    == 200
                )
                assert (
                    client.put(
                        "/v1/spaces/personal:alice/profile/alice",
                        headers=alice_headers,
                        json={"static_facts": ["Alice personal cache fact"], "merge": False},
                    ).status_code
                    == 200
                )
                assert (
                    client.get(
                        "/v1/spaces/personal:alice/profile/alice", headers=alice_headers
                    ).status_code
                    == 200
                )

                # Locate Alice's normal team memory ID & URI
                team_items = client.portal.call(
                    engine.list_memories, alice_ctx, "team:vault", "mem://"
                )
                alice_normal_mem = next(
                    m for m in team_items if alice_team_src_id in m.source_ids
                )
                alice_team_log_mem = next(
                    m for m in team_items if alice_team_log_src_id in m.source_ids
                )

                # Non-admin member Bob receives HTTP 403 on POST /v1/spaces/team:vault/archive
                forbid_arch = client.post(
                    "/v1/spaces/team:vault/archive",
                    headers=bob_headers,
                    json={"older_than_days": 0, "include_offloaded": True, "limit": 100},
                )
                assert forbid_arch.status_code == 403

                # Admin archives team:vault -> HTTP 200
                arch_team = client.post(
                    "/v1/spaces/team:vault/archive",
                    headers=admin_headers,
                    json={"older_than_days": 0, "include_offloaded": True, "limit": 100},
                )
                assert arch_team.status_code == 200, arch_team.text
                arch_body = arch_team.json()
                assert arch_body["archive_enabled"] is True
                assert arch_body["scanned_sources"] == 3
                assert arch_body["archived_count"] == 3
                assert arch_body["skipped_count"] == 0
                assert arch_body["archived_bytes"] >= len(oversized_log.encode("utf-8"))

                # Alice archives personal:alice -> HTTP 200
                arch_personal = client.post(
                    "/v1/spaces/personal:alice/archive",
                    headers=alice_headers,
                    json={},
                )
                assert arch_personal.status_code == 200, arch_personal.text
                assert arch_personal.json()["archived_count"] == 1

                # Re-running archive is idempotent (0 scanned)
                arch_again = client.post(
                    "/v1/spaces/team:vault/archive",
                    headers=admin_headers,
                    json={},
                )
                assert arch_again.status_code == 200
                assert arch_again.json()["scanned_sources"] == 0
                assert arch_again.json()["archived_count"] == 0

                # Raw DB holds ONLY compact [ARCHIVED:src_id] placeholder, never plaintext;
                # S3 holds MHA1 ciphertext with zero plaintext and zero plaintext "alice" in keys!
                with sqlite3.connect(str(db_path)) as conn:
                    row = conn.execute(
                        "SELECT content, content_hash FROM memory_sources WHERE id = ?",
                        (alice_team_src_id,),
                    ).fetchone()
                    assert row is not None
                    assert row[0] == f"[ARCHIVED:{alice_team_src_id}]"
                    assert row[1] == hashlib.md5(normal_team_text.encode("utf-8")).hexdigest()
                assert len(s3_store) == 4
                for obj_key, ct_bytes in s3_store.items():
                    subject_segment = obj_key.split("/")[-2]
                    assert len(subject_segment) == 64
                    assert all(ch in "0123456789abcdef" for ch in subject_segment)
                    if "team%3Avault" in obj_key:
                        assert "alice" not in obj_key
                        assert "bob" not in obj_key
                    assert ct_bytes.startswith(ARCHIVE_CIPHERTEXT_MAGIC)
                    assert b"BUILD_LOG_START_MARKER" not in ct_bytes
                    assert b"AES-256-GCM" not in ct_bytes
                assert any(method == "PUT" for method, _ in s3_calls)

                # Repeat retain() with identical content still deduplicates via content_hash
                dup_retain = client.post(
                    "/v1/spaces/team:vault/retain",
                    headers=alice_headers,
                    json={"content": normal_team_text, "visibility": "team"},
                )
                assert dup_retain.status_code == 202
                assert dup_retain.json()["deduplicated"] is True
                assert dup_retain.json()["source_id"] == alice_team_src_id

                # --- All 5 Read Paths MUST Transparently Rehydrate Exact Original Plaintext ---
                # Path 1: GET /v1/memories/{id}/provenance
                prov_resp = client.get(
                    f"/v1/memories/{alice_normal_mem.id}/provenance",
                    headers=alice_headers,
                )
                assert prov_resp.status_code == 200, prov_resp.text
                prov_list = prov_resp.json()
                assert len(prov_list) == 1
                assert prov_list[0]["content"] == normal_team_text

                # Path 2: GET /v1/uri/read?tier=L2 (normal memory)
                l2_normal = client.get(
                    "/v1/uri/read",
                    headers=alice_headers,
                    params={
                        "space_id": "team:vault",
                        "uri": alice_normal_mem.uri_path,
                        "tier": "L2",
                    },
                )
                assert l2_normal.status_code == 200, l2_normal.text
                assert normal_team_text in l2_normal.json()["content"]
                assert f"[ARCHIVED:{alice_team_src_id}]" not in l2_normal.json()["content"]

                # Path 3: GET /v1/uri/read?tier=L2 for offloaded refs/{source_id}.md
                l2_ref = client.get(
                    "/v1/uri/read",
                    headers=alice_headers,
                    params={
                        "space_id": "team:vault",
                        "uri": alice_team_log_mem.uri_path,
                        "tier": "L2",
                    },
                )
                assert l2_ref.status_code == 200, l2_ref.text
                assert "BUILD_LOG_START_MARKER" in l2_ref.json()["content"]
                assert "BUILD_LOG_END_MARKER" in l2_ref.json()["content"]
                assert f"[ARCHIVED:{alice_team_log_src_id}]" not in l2_ref.json()["content"]

                # Path 4: Personal .md sync & BufferWorker resync rehydrate archived personal ref
                local_ref_file = (
                    export_dir / "personal" / "alice" / "refs" / f"{alice_personal_log_src_id}.md"
                )
                assert local_ref_file.is_file()
                # Overwrite local ref file with stale marker and trigger Personal MD sync
                local_ref_file.write_text("STALE_LOCAL_PLACEHOLDER", encoding="utf-8")
                sync_resp = client.post(
                    "/v1/personal/md/sync",
                    headers=alice_headers,
                    json={"space_id": "personal:alice", "subject_id": "alice"},
                )
                assert sync_resp.status_code == 200, sync_resp.text
                restored_ref_text = local_ref_file.read_text(encoding="utf-8")
                assert "BUILD_LOG_START_MARKER" in restored_ref_text
                assert "BUILD_LOG_END_MARKER" in restored_ref_text
                assert f"[ARCHIVED:{alice_personal_log_src_id}]" not in restored_ref_text

                # Also verify BufferWorker resync preserves rehydrated personal ref
                local_ref_file.write_text("STALE_BEFORE_BUFFER_FLUSH", encoding="utf-8")
                client.post(
                    "/v1/spaces/personal:alice/retain",
                    headers=alice_headers,
                    json={"content": "Alice added a small personal note.", "visibility": "private"},
                )
                client.portal.call(engine.flush_buffer, alice_ctx, "personal:alice", "alice")
                after_buf_ref_text = local_ref_file.read_text(encoding="utf-8")
                assert "BUILD_LOG_START_MARKER" in after_buf_ref_text
                assert f"[ARCHIVED:{alice_personal_log_src_id}]" not in after_buf_ref_text

                # Path 5: POST /v1/spaces/team:vault/reflect (max_hops=3) rehydrates Hop-3 sources
                reflect_resp = client.post(
                    "/v1/spaces/team:vault/reflect",
                    headers=alice_headers,
                    json={
                        "query": "MemoHub v1.0 AES-256-GCM 架构决议",
                        "max_hops": 3,
                        "top_k": 5,
                    },
                )
                assert reflect_resp.status_code == 200, reflect_resp.text
                reflect_body = reflect_resp.json()
                assert reflect_body["hops_executed"] == 3
                source_citations = [
                    c for c in reflect_body["citations"] if c["kind"] == "source"
                ]
                assert source_citations, f"Expected Hop-3 source citation: {reflect_body}"
                assert any(
                    "AES-256-GCM" in c["excerpt"] or "BUILD_LOG_START_MARKER" in c["excerpt"]
                    for c in source_citations
                )
                assert all("[ARCHIVED:" not in c["excerpt"] for c in source_citations)

                # --- S3 Ciphertext Tampering -> HTTP 502 ArchiveIntegrityError ---
                team_blobs = client.portal.call(
                    repo.get_cold_archive_blobs, alice_ctx, [alice_team_src_id]
                )
                target_blob = team_blobs[alice_team_src_id]
                original_ct = s3_store[target_blob.object_key]
                tampered_ct = bytearray(original_ct)
                tampered_ct[-1] ^= 0xFF
                s3_store[target_blob.object_key] = bytes(tampered_ct)

                assert (
                    client.get(
                        f"/v1/memories/{alice_normal_mem.id}/provenance",
                        headers=alice_headers,
                    ).status_code
                    == 502
                )
                assert (
                    client.get(
                        "/v1/uri/read",
                        headers=alice_headers,
                        params={
                            "space_id": "team:vault",
                            "uri": alice_normal_mem.uri_path,
                            "tier": "L2",
                        },
                    ).status_code
                    == 502
                )
                assert (
                    client.post(
                        "/v1/spaces/team:vault/reflect",
                        headers=alice_headers,
                        json={"query": "MemoHub v1.0 AES-256-GCM 架构决议", "max_hops": 3},
                    ).status_code
                    == 502
                )
                # Restore ciphertext -> reads succeed again
                s3_store[target_blob.object_key] = original_ct
                assert (
                    client.get(
                        f"/v1/memories/{alice_normal_mem.id}/provenance",
                        headers=alice_headers,
                    ).status_code
                    == 200
                )

                # Capture Alice's v1 key BEFORE erasure
                key_v1 = client.portal.call(repo.get_active_subject_key, alice_ctx, "alice")
                assert key_v1 is not None
                assert key_v1.key_version == 1
                assert key_v1.kms_provider == kms_mode

                # Scoped team:vault erase deletes Alice's 2 team S3 blobs, sparing personal:alice
                erase_team = client.delete(
                    "/v1/subjects/alice/erasure",
                    headers=admin_headers,
                    params={"space_id": "team:vault"},
                )
                assert erase_team.status_code == 200, erase_team.text
                assert erase_team.json()["erased"]["archive_blobs"] == 2
                assert erase_team.json()["erased"]["archived_objects_deleted"] == 2
                assert erase_team.json()["erased"]["destroyed_keys"] == 0
                assert target_blob.object_key not in s3_store
                # personal:alice still decrypts cleanly while key_v1 remains active!
                personal_items = client.portal.call(
                    engine.list_memories, alice_ctx, "personal:alice", "mem://"
                )
                personal_ref_mem = next(
                    m for m in personal_items if alice_personal_log_src_id in m.source_ids
                )
                assert (
                    client.get(
                        f"/v1/memories/{personal_ref_mem.id}/provenance",
                        headers=alice_headers,
                    ).status_code
                    == 200
                )

                # Full erase of Alice wipes personal:alice S3 blob, Redis cache, & shreds key_v1!
                erase_all = client.delete(
                    "/v1/subjects/alice/erasure",
                    headers=alice_headers,
                )
                assert erase_all.status_code == 200, erase_all.text
                assert erase_all.json()["erased"]["archive_blobs"] == 1
                assert erase_all.json()["erased"]["archived_objects_deleted"] == 1
                assert erase_all.json()["erased"]["destroyed_keys"] == 1

                # Only Bob's 1 S3 object survives; Alice's Redis cache keys == 0;
                # Alice has 0 residue across both spaces (13 tables + MD), while Bob stays intact!
                assert len(s3_store) == 1
                assert not [k for k in fake_redis._store if "alice" in k]
                for sp in ("team:vault", "personal:alice"):
                    residue, details = _count_erasure_residue(
                        repo, export_dir, tenant_id="t_arch", subject_id="alice", space_id=sp
                    )
                    assert residue == 0, f"space={sp}: {details}"
                bob_items = client.portal.call(
                    engine.list_memories, bob_ctx, "team:vault", "mem://"
                )
                assert len(bob_items) == 1
                bob_prov = client.get(
                    f"/v1/memories/{bob_items[0].id}/provenance", headers=bob_headers
                )
                assert bob_prov.status_code == 200
                assert bob_prov.json()[0]["content"] == bob_team_text

                # Old key_v1 is permanently destroyed with zeroed wrapped_dek & dek_nonce
                destroyed_v1 = client.portal.call(repo.get_subject_key_by_id, alice_ctx, key_v1.id)
                assert destroyed_v1 is not None
                assert destroyed_v1.status == SubjectKeyStatus.DESTROYED
                assert destroyed_v1.wrapped_dek == ""
                assert destroyed_v1.dek_nonce == ""
                assert destroyed_v1.destroyed_at is not None
                with pytest.raises(CryptoShreddedError):
                    client.portal.call(kms_provider.unwrap_dek, destroyed_v1)

                # Re-retain, flush & re-archive Alice -> key rotates to version=2 with fresh key_id
                r_v2 = client.post(
                    "/v1/spaces/team:vault/retain",
                    headers=alice_headers,
                    json={"content": "Alice 密钥轮换 v2 归档验证内容", "visibility": "team"},
                )
                assert r_v2.status_code == 202
                src_v2_id = r_v2.json()["source_id"]
                assert (
                    client.portal.call(engine.flush_buffer, alice_ctx, "team:vault", "alice") >= 1
                )
                arch_v2 = client.post(
                    "/v1/spaces/team:vault/archive",
                    headers=admin_headers,
                    json={},
                )
                assert arch_v2.status_code == 200
                assert arch_v2.json()["archived_count"] == 1

                key_v2 = client.portal.call(repo.get_active_subject_key, alice_ctx, "alice")
                assert key_v2 is not None
                assert key_v2.id != key_v1.id
                assert key_v2.key_version == 2

                team_items_v2 = client.portal.call(
                    engine.list_memories, alice_ctx, "team:vault", "mem://"
                )
                mem_v2 = next(m for m in team_items_v2 if src_v2_id in m.source_ids)
                prov_v2 = client.get(
                    f"/v1/memories/{mem_v2.id}/provenance",
                    headers=alice_headers,
                )
                assert prov_v2.status_code == 200
                assert prov_v2.json()[0]["content"] == "Alice 密钥轮换 v2 归档验证内容"

                # Destroying key_v2 out-of-band causes GET provenance to return HTTP 410 Gone
                assert client.portal.call(repo.destroy_subject_keys, alice_ctx, "alice") == 1
                shredded_resp = client.get(
                    f"/v1/memories/{mem_v2.id}/provenance",
                    headers=alice_headers,
                )
                assert shredded_resp.status_code == 410
            finally:
                client.portal.call(engine.stop)
                client.portal.call(engine.aclose)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(repo.close())


# ---------------------------------------------------------------------------
# 4. Concurrent Erasure During Archive Rolls Back Uploaded S3 Object (0 Orphans)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_erasure_during_archive_rolls_back_s3_object_zero_orphans(
    tmp_path: Path,
) -> None:
    """If a source is erased mid-upload (mark_source_archived=False), S3 object is rolled back."""
    repo = SqliteRepository(str(tmp_path / "race.db"), embedding_dim=16)
    await repo.init_schema()
    alice = RequestContext(tenant_id="t_race", user_id="alice", agent_id="claude", roles=["owner"])
    space_id = "personal:alice"

    async def _erase_mid_put(key: str, data: bytes) -> None:
        del key, data
        # Simulate another replica erasing Alice's source right before mark_source_archived commits
        await repo.cascade_erase_subject(alice, space_id, "alice")

    s3_store, s3_calls, s3_transport = _make_inmemory_s3_transport(on_put=_erase_mid_put)
    cfg = Settings(
        _env_file=None,
        mode="personal",
        embedding_dim=16,
        buffer_turns=20,
        enable_archive=True,
        kms_provider="local",
        kms_master_key=_TEST_MASTER_HEX,
        archive_s3_endpoint=_TEST_S3_ENDPOINT,
        archive_s3_bucket=_TEST_S3_BUCKET,
        archive_s3_access_key=_TEST_S3_ACCESS_KEY,
        archive_s3_secret_key=_TEST_S3_SECRET_KEY,
        enable_md_projection=False,
    )
    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16),
        projector=UriProjector(str(tmp_path / "md_race"), enable_local_md=False),
        kms=LocalMasterKeyProvider(_TEST_MASTER_HEX),
        archive=S3CompatibleArchiveBackend(
            endpoint=_TEST_S3_ENDPOINT,
            bucket=_TEST_S3_BUCKET,
            access_key=_TEST_S3_ACCESS_KEY,
            secret_key=_TEST_S3_SECRET_KEY,
            region=_TEST_S3_REGION,
            path_style=True,
            transport=s3_transport,
        ),
    )

    try:
        await engine.start()
        await engine.retain(
            alice,
            space_id,
            RetainRequest(
                content="Source racing with concurrent erasure",
                visibility=Visibility.PRIVATE,
            ),
        )
        await engine.flush_buffer(alice, space_id, "alice")

        resp = await engine.archive_space_sources(
            alice, space_id, ArchiveRequest(older_than_days=0)
        )
        assert resp.archive_enabled is True
        assert resp.scanned_sources == 1
        assert resp.archived_count == 0
        assert resp.skipped_count == 1
        assert s3_store == {}, (
            f"Expected zero orphan S3 objects after rollback, got {list(s3_store)}"
        )
        assert any(m == "PUT" for m, _ in s3_calls)
        assert any(m == "DELETE" for m, _ in s3_calls)
        residue, details = _count_erasure_residue(
            repo, tmp_path / "md_race", tenant_id="t_race", subject_id="alice", space_id=None
        )
        assert residue == 0, details
    finally:
        await engine.stop()
        await engine.aclose()
        await repo.close()


@pytest.mark.asyncio
async def test_archive_put_failure_and_mid_kms_erasure_leave_zero_stranded_subject_keys(
    tmp_path: Path,
) -> None:
    """S3 PUT error or mid-wrap_dek erasure MUST leave zero active subject_keys in DB."""
    repo = SqliteRepository(str(tmp_path / "stranded_key.db"), embedding_dim=16)
    await repo.init_schema()
    export_dir = tmp_path / "md_stranded"
    export_dir.mkdir()
    alice = RequestContext(
        tenant_id="t_strand", user_id="alice", agent_id="claude", roles=["owner"]
    )
    space_id = "personal:alice"

    # Case A: S3 PUT fails with HTTP 500 -> ArchiveIntegrityError raised, 0 subject_keys persisted
    async def _fail_s3_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(500, text="S3 Unavailable")

    cfg = Settings(
        _env_file=None,
        mode="personal",
        embedding_dim=16,
        buffer_turns=20,
        enable_archive=True,
        kms_provider="local",
        kms_master_key=_TEST_MASTER_HEX,
        archive_s3_endpoint=_TEST_S3_ENDPOINT,
        archive_s3_bucket=_TEST_S3_BUCKET,
        archive_s3_access_key=_TEST_S3_ACCESS_KEY,
        archive_s3_secret_key=_TEST_S3_SECRET_KEY,
        enable_md_projection=False,
    )
    failing_engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16),
        projector=UriProjector(str(export_dir), enable_local_md=False),
        kms=LocalMasterKeyProvider(_TEST_MASTER_HEX),
        archive=S3CompatibleArchiveBackend(
            endpoint=_TEST_S3_ENDPOINT,
            bucket=_TEST_S3_BUCKET,
            access_key=_TEST_S3_ACCESS_KEY,
            secret_key=_TEST_S3_SECRET_KEY,
            region=_TEST_S3_REGION,
            path_style=True,
            transport=httpx.MockTransport(_fail_s3_handler),
        ),
    )

    try:
        await failing_engine.start()
        await failing_engine.retain(
            alice,
            space_id,
            RetainRequest(content="Source whose S3 PUT fails", visibility=Visibility.PRIVATE),
        )
        await failing_engine.flush_buffer(alice, space_id, "alice")

        with pytest.raises(ArchiveIntegrityError):
            await failing_engine.archive_space_sources(
                alice, space_id, ArchiveRequest(older_than_days=0)
            )
        assert await repo.get_active_subject_key(alice, "alice") is None
        await failing_engine.erase_subject(alice, space_id, "alice")
        res_a, det_a = _count_erasure_residue(
            repo, export_dir, tenant_id="t_strand", subject_id="alice", space_id=None
        )
        assert res_a == 0, det_a
    finally:
        await failing_engine.stop()
        await failing_engine.aclose()

    # Case B: Erasure completes while wrap_dek is awaiting HTTP KMS I/O -> 0 S3 & 0 subject_keys
    s3_store, _s3_calls, s3_transport = _make_inmemory_s3_transport()

    class _ErasureMidWrapKms(LocalMasterKeyProvider):
        async def wrap_dek(
            self,
            dek: bytes,
            *,
            tenant_id: str,
            subject_id_hash: str,
            key_id: str,
        ) -> tuple[str, str]:
            # Simulate concurrent replica erasure completing mid-KMS HTTP await
            await repo.cascade_erase_subject(alice, space_id, "alice")
            return await super().wrap_dek(
                dek, tenant_id=tenant_id, subject_id_hash=subject_id_hash, key_id=key_id
            )

    mid_kms_engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16),
        projector=UriProjector(str(export_dir), enable_local_md=False),
        kms=_ErasureMidWrapKms(_TEST_MASTER_HEX),
        archive=S3CompatibleArchiveBackend(
            endpoint=_TEST_S3_ENDPOINT,
            bucket=_TEST_S3_BUCKET,
            access_key=_TEST_S3_ACCESS_KEY,
            secret_key=_TEST_S3_SECRET_KEY,
            region=_TEST_S3_REGION,
            path_style=True,
            transport=s3_transport,
        ),
    )

    try:
        await mid_kms_engine.start()
        await mid_kms_engine.retain(
            alice,
            space_id,
            RetainRequest(content="Source erased mid-KMS wrap_dek", visibility=Visibility.PRIVATE),
        )
        await mid_kms_engine.flush_buffer(alice, space_id, "alice")

        resp = await mid_kms_engine.archive_space_sources(
            alice, space_id, ArchiveRequest(older_than_days=0)
        )
        assert resp.scanned_sources == 1
        assert resp.archived_count == 0
        assert resp.skipped_count == 1
        assert s3_store == {}
        assert await repo.get_active_subject_key(alice, "alice") is None
        res_b, det_b = _count_erasure_residue(
            repo, export_dir, tenant_id="t_strand", subject_id="alice", space_id=None
        )
        assert res_b == 0, det_b
    finally:
        await mid_kms_engine.stop()
        await mid_kms_engine.aclose()
        await repo.close()


@pytest.mark.asyncio
async def test_two_replica_concurrent_archive_and_erase_serialize_zero_orphans_zero_residue(
    tmp_path: Path,
) -> None:
    """Two replicas sharing Redis lock serialize archive_space_sources vs erase_subject."""
    repo = SqliteRepository(str(tmp_path / "two_replica_race.db"), embedding_dim=16)
    await repo.init_schema()
    export_dir = tmp_path / "md_two_replica"
    export_dir.mkdir()
    fake_redis = FakeAsyncRedis()

    put_entered = asyncio.Event()
    put_release = asyncio.Event()
    shared_s3_store: dict[str, bytes] = {}
    s3_prefix = f"/{_TEST_S3_BUCKET}/"

    async def _shared_s3_handler(request: httpx.Request) -> httpx.Response:
        _verify_aws_sigv4(
            request,
            access_key=_TEST_S3_ACCESS_KEY,
            secret_key=_TEST_S3_SECRET_KEY,
            region=_TEST_S3_REGION,
        )
        key = request.url.path[len(s3_prefix) :]
        if request.method == "PUT":
            if not put_entered.is_set():
                put_entered.set()
                await put_release.wait()
            shared_s3_store[key] = bytes(request.content)
            return httpx.Response(200)
        if request.method == "GET":
            if key not in shared_s3_store:
                return httpx.Response(404)
            return httpx.Response(200, content=shared_s3_store[key])
        if request.method == "DELETE":
            if key not in shared_s3_store:
                return httpx.Response(404)
            del shared_s3_store[key]
            return httpx.Response(204)
        return httpx.Response(405)

    def _make_replica() -> MemoHubEngine:
        cfg = Settings(
            _env_file=None,
            mode="personal",
            embedding_dim=16,
            buffer_turns=20,
            enable_redis=True,
            redis_url="redis://127.0.0.1:6379/0",
            enable_archive=True,
            kms_provider="local",
            kms_master_key=_TEST_MASTER_HEX,
            archive_s3_endpoint=_TEST_S3_ENDPOINT,
            archive_s3_bucket=_TEST_S3_BUCKET,
            archive_s3_access_key=_TEST_S3_ACCESS_KEY,
            archive_s3_secret_key=_TEST_S3_SECRET_KEY,
            enable_md_projection=False,
        )
        c, lk = build_cache_and_lock(cfg, redis_client=fake_redis)
        return MemoHubEngine(
            cfg=cfg,
            repo=repo,
            guard=WriteGuard(block_prompt_injection=True),
            router=FakeModelRouter(dim=16),
            projector=UriProjector(str(export_dir), enable_local_md=False),
            cache=c,
            lock=lk,
            kms=LocalMasterKeyProvider(_TEST_MASTER_HEX),
            archive=S3CompatibleArchiveBackend(
                endpoint=_TEST_S3_ENDPOINT,
                bucket=_TEST_S3_BUCKET,
                access_key=_TEST_S3_ACCESS_KEY,
                secret_key=_TEST_S3_SECRET_KEY,
                region=_TEST_S3_REGION,
                path_style=True,
                transport=httpx.MockTransport(_shared_s3_handler),
            ),
        )

    replica1 = _make_replica()
    replica2 = _make_replica()
    alice = RequestContext(
        tenant_id="t_rep2", user_id="alice", agent_id="claude", roles=["owner"]
    )
    space_id = "personal:alice"

    try:
        await replica1.start()
        await replica2.start()

        # Seed source for Alice and flush
        await replica1.retain(
            alice,
            space_id,
            RetainRequest(
                content="Two-replica concurrent archive vs erase test source",
                visibility=Visibility.PRIVATE,
            ),
        )
        await replica1.flush_buffer(alice, space_id, "alice")

        # Replica 1 starts archiving and pauses mid-PUT holding subject:t_rep2:alice
        t_arch = asyncio.create_task(
            replica1.archive_space_sources(alice, space_id, ArchiveRequest(older_than_days=0))
        )
        await put_entered.wait()

        # Replica 2 starts erase_subject concurrently -> MUST block on subject:t_rep2:alice lock!
        t_erase = asyncio.create_task(replica2.erase_subject(alice, space_id, "alice"))
        await asyncio.sleep(0.05)
        assert not t_erase.done(), "Replica 2 erase MUST wait on subject distributed lock"

        # Release Replica 1 PUT -> commits blob, releases lock -> Replica 2 sees blob & deletes S3!
        put_release.set()
        arch_res, erase_res = await asyncio.gather(t_arch, t_erase)
        assert arch_res.archived_count == 1
        assert erase_res["archive_blobs"] == 1
        assert erase_res["archived_objects_deleted"] == 1
        assert erase_res["destroyed_keys"] == 1
        assert shared_s3_store == {}, (
            f"Expected 0 orphan S3 objects across replicas, got {list(shared_s3_store)}"
        )
        res, details = _count_erasure_residue(
            repo, export_dir, tenant_id="t_rep2", subject_id="alice", space_id=None
        )
        assert res == 0, details
    finally:
        await replica1.stop()
        await replica2.stop()
        await replica1.aclose()
        await replica2.aclose()
        await repo.close()


# ---------------------------------------------------------------------------
# 5. MemoHubEngine.aclose & FastAPI Lifespan Shutdown Resource Cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_engine_aclose_closes_cache_lock_kms_and_archive(tmp_path: Path) -> None:
    """Verify MemoHubEngine.aclose() invokes aclose() on cache, lock, kms, and archive."""
    closed: list[str] = []

    class _TrackingCache(RedisHotCache):
        async def aclose(self) -> None:
            closed.append("cache")
            await super().aclose()

    class _TrackingLock(RedisDistributedLock):
        async def aclose(self) -> None:
            closed.append("lock")
            await super().aclose()

    class _TrackingKms(LocalMasterKeyProvider):
        async def aclose(self) -> None:
            closed.append("kms")

    class _TrackingArchive(S3CompatibleArchiveBackend):
        async def aclose(self) -> None:
            closed.append("archive")
            await super().aclose()

    repo = SqliteRepository(str(tmp_path / "close.db"), embedding_dim=16)
    await repo.init_schema()
    fake_redis = FakeAsyncRedis()
    cfg = Settings(_env_file=None, mode="personal", embedding_dim=16, enable_md_projection=False)
    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16),
        projector=UriProjector(str(tmp_path / "md_close"), enable_local_md=False),
        cache=_TrackingCache(fake_redis),
        lock=_TrackingLock(fake_redis),
        kms=_TrackingKms(_TEST_MASTER_HEX),
        archive=_TrackingArchive(
            endpoint=_TEST_S3_ENDPOINT,
            bucket=_TEST_S3_BUCKET,
            access_key=_TEST_S3_ACCESS_KEY,
            secret_key=_TEST_S3_SECRET_KEY,
            region=_TEST_S3_REGION,
        ),
    )
    try:
        await engine.aclose()
        assert closed == ["cache", "lock", "kms", "archive"]
    finally:
        await repo.close()


def test_fastapi_lifespan_calls_engine_aclose_on_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FastAPI lifespan teardown MUST call engine.stop(), engine.aclose(), and repo.close()."""
    lifecycle: list[str] = []

    class _FakeRepo:
        async def init_schema(self) -> None:
            lifecycle.append("init_schema")

        async def close(self) -> None:
            lifecycle.append("repo.close")

    class _FakeEngine:
        def __init__(self) -> None:
            self.repo = _FakeRepo()

        async def start(self) -> None:
            lifecycle.append("engine.start")

        async def stop(self) -> None:
            lifecycle.append("engine.stop")

        async def aclose(self) -> None:
            lifecycle.append("engine.aclose")

    fake_engine = _FakeEngine()
    monkeypatch.setattr(app_module, "_engine", None)
    monkeypatch.setattr(app_module, "_create_engine", lambda: fake_engine)
    app.dependency_overrides.clear()
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
    assert lifecycle == [
        "init_schema",
        "engine.start",
        "engine.stop",
        "engine.aclose",
        "repo.close",
    ]

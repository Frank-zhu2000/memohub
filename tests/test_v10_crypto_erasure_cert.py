"""End-to-end TDD suite for MemoHub v1.0-M2: dry_run, crypto-shredding, post-scan & HMAC certs."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

import memohub.api.app as app_module
import memohub.mcp_server.server as mcp_server_mod
from memohub.api.app import app, get_engine, get_request_context
from memohub.config import Settings
from memohub.core.cache_lock import RedisDistributedLock, RedisHotCache, build_cache_and_lock
from memohub.core.cold_archive import S3CompatibleArchiveBackend
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.kms import LocalMasterKeyProvider
from memohub.core.uri_projector import UriProjector
from memohub.exceptions import CryptoShreddedError
from memohub.models import (
    AclGrantRequest,
    AclPermission,
    ArchiveRequest,
    DreamRequest,
    ExtractedFact,
    ExtractionResult,
    FactType,
    ProfileUpdateRequest,
    RequestContext,
    RetainRequest,
    ReviewKind,
    ReviewSubmitRequest,
    SlotUpsertRequest,
    SpaceKind,
    SpaceRecord,
    SubjectKeyStatus,
    Visibility,
    compute_subject_key_hash,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter
from tests.test_cache_lock import FakeAsyncRedis
from tests.test_kms_and_s3 import _verify_aws_sigv4
from tests.test_week2_acceptance import _header_request_context

_MASTER_HEX = "1122334455667788" * 4
_CERT_SECRET = "m2-e2e-cert-signing-secret-key-2026"
_S3_ACCESS_KEY = "AKIA_M2_E2E_KEY"
_S3_SECRET_KEY = "SUPER_SECRET_M2_E2E_S3_KEY"
_S3_BUCKET = "memohub-m2-e2e"
_S3_ENDPOINT = "http://127.0.0.1:9000"
_S3_REGION = "us-east-1"


def _make_inmemory_s3(
    bucket: str = _S3_BUCKET,
    *,
    block_delete_keys: set[str] | None = None,
    fail_delete_keys: set[str] | None = None,
) -> tuple[dict[str, bytes], list[tuple[str, str]], S3CompatibleArchiveBackend]:
    store: dict[str, bytes] = {}
    calls: list[tuple[str, str]] = []
    prefix = f"/{bucket}/"
    blocked = block_delete_keys if block_delete_keys is not None else set()
    failing = fail_delete_keys if fail_delete_keys is not None else set()

    async def _handler(request: httpx.Request) -> httpx.Response:
        _verify_aws_sigv4(
            request,
            access_key=_S3_ACCESS_KEY,
            secret_key=_S3_SECRET_KEY,
            region=_S3_REGION,
        )
        assert request.url.path.startswith(prefix), f"Unexpected S3 path: {request.url.path}"
        key = request.url.path[len(prefix) :]
        calls.append((request.method.upper(), key))
        if request.method == "PUT":
            store[key] = bytes(request.content)
            return httpx.Response(200)
        if request.method == "HEAD":
            return httpx.Response(200 if key in store else 404)
        if request.method == "GET":
            if key not in store:
                return httpx.Response(404, text="NoSuchKey")
            return httpx.Response(200, content=store[key])
        if request.method == "DELETE":
            if key in failing:
                return httpx.Response(500, text="InternalError")
            if key not in store:
                return httpx.Response(404)
            if key in blocked:
                # Simulate a stubborn/failing physical deletion that leaves object intact
                return httpx.Response(204)
            del store[key]
            return httpx.Response(204)
        return httpx.Response(405)

    backend = S3CompatibleArchiveBackend(
        endpoint=_S3_ENDPOINT,
        bucket=bucket,
        access_key=_S3_ACCESS_KEY,
        secret_key=_S3_SECRET_KEY,
        region=_S3_REGION,
        prefix="memohub-m2",
        transport=httpx.MockTransport(_handler),
    )
    return store, calls, backend


def _entity_extractor(text: str, existing_indexed: list[tuple[int, str]]) -> ExtractionResult:
    del existing_indexed
    facts: list[ExtractedFact] = []
    static: list[str] = []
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
                entities=["MemoHub", "ComplianceEngine"],
            )
        )
        if "STATIC:" in line:
            static.append(line.split("STATIC:", 1)[1].strip())
    return ExtractionResult(add=facts, profile_static=static, profile_dynamic=[])


@asynccontextmanager
async def _open_mcp_client(server: Any) -> AsyncIterator[ClientSession]:
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                server._lowlevel_server.run,
                server_streams[0],
                server_streams[1],
                server._lowlevel_server.create_initialization_options(),
            )
            async with ClientSession(client_streams[0], client_streams[1]) as session:
                await session.initialize()
                yield session
            tg.cancel_scope.cancel()


def _parse_mcp_payload(result: Any) -> dict[str, Any]:
    assert not result.is_error, f"MCP tool failed: {result.content}"
    if getattr(result, "structured_content", None) is not None:
        return dict(result.structured_content)
    return json.loads(result.content[0].text)


async def _seed_rich_subject_state(
    engine: MemoHubEngine,
    repo: SqliteRepository,
    *,
    tenant_id: str,
    subject_id: str,
    team_space: str,
    seed_personal: bool = True,
    seed_bob: bool = True,
) -> dict[str, Any]:
    """Seed facts, derived L2_observation, slots, reviews, S3 blobs, Redis cache, and .md."""
    subj_ctx = RequestContext(
        tenant_id=tenant_id, user_id=subject_id, agent_id="claude", roles=["owner"]
    )
    admin_ctx = RequestContext(
        tenant_id=tenant_id, user_id="dpo_admin", agent_id="claude", roles=["admin"]
    )
    bob_ctx = RequestContext(
        tenant_id=tenant_id, user_id="bob", agent_id="claude", roles=["member"]
    )

    # Team space owned by admin; grant write to subject and bob
    await repo.ensure_space(
        admin_ctx,
        SpaceRecord(
            id=team_space,
            tenant_id=tenant_id,
            kind=SpaceKind.TEAM,
            owner_id="dpo_admin",
            default_visibility=Visibility.TEAM,
        ),
    )
    await engine.grant_acl(
        admin_ctx,
        team_space,
        AclGrantRequest(principal_id=subject_id, permission=AclPermission.WRITE),
    )
    await engine.grant_acl(
        admin_ctx,
        team_space,
        AclGrantRequest(principal_id="bob", permission=AclPermission.WRITE),
    )

    # Subject team facts (2 sources -> 2 facts -> Dream can synthesize derived L2_observation)
    await engine.retain(
        subj_ctx,
        team_space,
        RetainRequest(
            content="STATIC: Prefers audited architecture\nTeam design note one for MemoHub",
            visibility=Visibility.TEAM,
        ),
    )
    await engine.retain(
        subj_ctx,
        team_space,
        RetainRequest(
            content="Team design note two for ComplianceEngine audit trail",
            visibility=Visibility.TEAM,
        ),
    )
    assert await engine.flush_buffer(subj_ctx, team_space, subject_id) >= 2

    if seed_bob:
        await engine.retain(
            bob_ctx,
            team_space,
            RetainRequest(
                content="Bob shared sprint milestone for MemoHub release",
                visibility=Visibility.TEAM,
            ),
        )
        assert await engine.flush_buffer(bob_ctx, team_space, "bob") >= 1

    # Dream consolidation produces a shared team L2_observation derived from subject (+ bob)
    dream_resp = await engine.run_dream(
        admin_ctx, team_space, DreamRequest(min_facts=2, visibility=Visibility.TEAM)
    )
    assert dream_resp.observations_created >= 1

    # Subject slot + pending review + warm Redis profile in team space
    await engine.upsert_slot(
        subj_ctx,
        team_space,
        "audit.clearance",
        SlotUpsertRequest(value="tier2", visibility=Visibility.TEAM),
    )
    await engine.submit_review(
        subj_ctx,
        team_space,
        ReviewSubmitRequest(
            kind=ReviewKind.MEMORY_ITEM,
            visibility=Visibility.TEAM,
            payload={"text": "Pending architecture proposal from subject"},
            reason="needs_approval",
        ),
    )
    await engine.update_profile(
        subj_ctx,
        team_space,
        subject_id,
        ProfileUpdateRequest(static_facts=["Team compliance lead"], merge=True),
    )
    # Warm Redis hot cache for team space
    team_prof = await engine.get_profile(subj_ctx, team_space, subject_id)
    assert "Team compliance lead" in team_prof.static_facts

    # Archive team space L0 sources -> encrypts with subject DEK & uploads to S3
    team_arch = await engine.archive_space_sources(
        admin_ctx, team_space, ArchiveRequest(older_than_days=0)
    )
    assert team_arch.archived_count >= 2

    personal_space = f"personal:{subject_id}"
    if seed_personal:
        await engine.retain(
            subj_ctx,
            personal_space,
            RetainRequest(
                content="STATIC: Personal secret habit\nPersonal private journal entry",
                visibility=Visibility.PRIVATE,
            ),
        )
        assert await engine.flush_buffer(subj_ctx, personal_space, subject_id) >= 1
        await engine.upsert_slot(
            subj_ctx,
            personal_space,
            "personal.theme",
            SlotUpsertRequest(value="dark", visibility=Visibility.PRIVATE),
        )
        # Warm Redis hot cache for personal space
        pers_prof = await engine.get_profile(subj_ctx, personal_space, subject_id)
        assert pers_prof.static_facts
        pers_arch = await engine.archive_space_sources(
            subj_ctx, personal_space, ArchiveRequest(older_than_days=0)
        )
        assert pers_arch.archived_count >= 1

    return {
        "subject_ctx": subj_ctx,
        "admin_ctx": admin_ctx,
        "bob_ctx": bob_ctx,
        "personal_space": personal_space,
        "team_space": team_space,
    }


def _headers(
    tenant_id: str,
    user_id: str,
    *,
    roles: str = "member",
    api_key: str = "",
) -> dict[str, str]:
    hdrs = {
        "X-Tenant-Id": tenant_id,
        "X-User-Id": user_id,
        "X-Agent-Id": "e2e-agent",
        "X-Roles": roles,
    }
    if api_key:
        hdrs["Authorization"] = f"Bearer {api_key}"
    return hdrs


# ---------------------------------------------------------------------------
# 1. dry_run=True Zero Side-Effects Preview & 403 Probe Guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e2e_dry_run_preview_all_stores_zero_side_effects_and_403_probe_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST/DELETE dry_run returns accurate cross-store counts with 0 mutations and 403 guard."""
    db_path = tmp_path / "m2_dry_run.db"
    md_dir = tmp_path / "md_view"
    subject_id = "alice_pii_secret_99"
    tenant_id = "t_m2_dry"

    cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(db_path),
        embedding_dim=16,
        buffer_turns=10,
        enable_redis=True,
        redis_url="redis://127.0.0.1:6379/0",
        enable_archive=True,
        kms_master_key=_MASTER_HEX,
        kms_key_id="kek-m2-dry",
        erasure_cert_signing_key=_CERT_SECRET,
        md_export_dir=str(md_dir),
        enable_md_projection=True,
    )
    repo = SqliteRepository(str(db_path), embedding_dim=16)
    await repo.init_schema()
    fake_redis = FakeAsyncRedis()
    cache, lock = build_cache_and_lock(cfg, redis_client=fake_redis)
    assert isinstance(cache, RedisHotCache)
    assert isinstance(lock, RedisDistributedLock)
    s3_store, _s3_calls, archive = _make_inmemory_s3()
    kms = LocalMasterKeyProvider(_MASTER_HEX, kek_id="kek-m2-dry")

    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16, extractor=_entity_extractor),
        projector=UriProjector(str(md_dir), enable_local_md=True),
        cache=cache,
        lock=lock,
        kms=kms,
        archive=archive,
    )

    monkeypatch.setattr(app_module.settings, "mode", "personal")
    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context

    try:
        await engine.start()
        seeded = await _seed_rich_subject_state(
            engine,
            repo,
            tenant_id=tenant_id,
            subject_id=subject_id,
            team_space="team:m2_dry",
        )
        s3_keys_before = set(s3_store.keys())
        subj_md_dir = md_dir / "personal" / subject_id
        md_files_before = sorted(
            p.relative_to(md_dir) for p in subj_md_dir.rglob("*") if p.is_file()
        )
        assert len(md_files_before) >= 5
        active_keys_before = await repo.list_active_subject_key_ids(
            seeded["subject_ctx"], subject_id
        )
        assert len(active_keys_before) == 1
        redis_keys_before = await cache.count_subject_keys(tenant_id, None, subject_id)
        assert redis_keys_before >= 2

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://memohub-test",
        ) as client:
            # 1. Authorized POST dry_run=true returns complete multi-store impact preview
            post_resp = await client.post(
                f"/v1/subjects/{subject_id}/erasure",
                headers=_headers(tenant_id, subject_id, roles="owner"),
                json={"dry_run": True, "reason": "gdpr_preview"},
            )
            assert post_resp.status_code == 200, post_resp.text
            body = post_resp.json()
            assert body["dry_run"] is True
            assert body["subject_id_hash"] == compute_subject_key_hash(tenant_id, subject_id)
            assert body["space_id"] is None
            assert body["request_id"] is None
            assert body["erased"] is None
            assert body["post_scan"] is None
            assert body["certificate"] is None
            assert subject_id not in json.dumps(body, ensure_ascii=False)

            preview = body["preview"]
            assert preview is not None
            db_counts = preview["db_counts"]
            assert db_counts["items"] >= 4
            assert db_counts["derived_observations"] >= 1
            assert db_counts["sources"] >= 3
            assert db_counts["profiles"] >= 2
            assert db_counts["slots"] >= 2
            assert db_counts["reviews"] >= 1
            assert db_counts["archive_blobs"] >= 3
            assert db_counts["active_keys"] == 1
            assert preview["s3_archive_objects"] == db_counts["archive_blobs"]
            assert preview["active_subject_keys"] == 1
            assert preview["redis_cache_keys"] == redis_keys_before
            assert preview["md_files"] == len(md_files_before)
            expected_unique_db = sum(
                v for k, v in db_counts.items() if k != "derived_observations"
            )
            assert preview["total_affected"] == (
                expected_unique_db + redis_keys_before + len(md_files_before)
            )

            # 2. Backward-compatible DELETE ?dry_run=true returns complete preview breakdown
            del_resp = await client.delete(
                f"/v1/subjects/{subject_id}/erasure",
                params={"dry_run": "true"},
                headers=_headers(tenant_id, subject_id, roles="owner"),
            )
            assert del_resp.status_code == 200, del_resp.text
            del_body = del_resp.json()
            assert del_body["dry_run"] is True
            assert del_body["subject_id"] == subject_id
            assert del_body["erased"] == {
                **db_counts,
                "s3_archive_objects": preview["s3_archive_objects"],
                "redis_cache_keys": preview["redis_cache_keys"],
                "md_files": preview["md_files"],
            }

            # 3. Unauthorized dry_run probes MUST be blocked with HTTP 403
            bob_post_probe = await client.post(
                f"/v1/subjects/{subject_id}/erasure",
                headers=_headers(tenant_id, "bob", roles="member"),
                json={"dry_run": True},
            )
            assert bob_post_probe.status_code == 403

            bob_del_probe = await client.delete(
                f"/v1/subjects/{subject_id}/erasure",
                params={"dry_run": "true"},
                headers=_headers(tenant_id, "bob", roles="member"),
            )
            assert bob_del_probe.status_code == 403

            admin_personal_post = await client.post(
                f"/v1/subjects/{subject_id}/erasure",
                headers=_headers(tenant_id, "dpo_admin", roles="admin"),
                json={"space_id": f"personal:{subject_id}", "dry_run": True},
            )
            assert admin_personal_post.status_code == 403

            admin_personal_del = await client.delete(
                f"/v1/subjects/{subject_id}/erasure",
                params={"space_id": f"personal:{subject_id}", "dry_run": "true"},
                headers=_headers(tenant_id, "dpo_admin", roles="admin"),
            )
            assert admin_personal_del.status_code == 403

            # Invalid traversal subject_id rejected with 422
            bad_subj = await client.post(
                "/v1/subjects/alice..evil/erasure",
                headers=_headers(tenant_id, "dpo_admin", roles="admin"),
                json={"dry_run": True},
            )
            assert bad_subj.status_code == 422

        # 4. Verify 100% ZERO mutations across DB, S3, Redis, DEK, .md, and erasure_requests
        assert set(s3_store.keys()) == s3_keys_before
        md_files_after = sorted(
            p.relative_to(md_dir) for p in subj_md_dir.rglob("*") if p.is_file()
        )
        assert md_files_after == md_files_before
        assert await repo.list_active_subject_key_ids(seeded["subject_ctx"], subject_id) == (
            active_keys_before
        )
        assert await cache.count_subject_keys(tenant_id, None, subject_id) == redis_keys_before
        assert await repo.list_erasure_requests(seeded["admin_ctx"]) == []
        # Re-preview returns exact identical counts
        second_preview = await engine.preview_erasure(seeded["subject_ctx"], None, subject_id)
        assert second_preview.db_counts == db_counts
    finally:
        app.dependency_overrides.clear()
        await engine.stop()
        await engine.aclose()
        await repo.close()


# ---------------------------------------------------------------------------
# 2. Team Mode Pre-Flight Signing Key Gate (503 BEFORE ANY MUTATION)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e2e_team_mode_missing_signing_key_fails_503_before_any_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Team mode missing both signing & KMS keys MUST return 503 before deleting a single row."""
    db_path = tmp_path / "m2_team_503.db"
    cfg = Settings(
        _env_file=None,
        mode="team",
        api_key="team-e2e-key",
        sqlite_path=str(db_path),
        embedding_dim=16,
        buffer_turns=10,
        enable_redis=True,
        redis_url="redis://127.0.0.1:6379/0",
        erasure_cert_signing_key="",
        kms_master_key="",
        enable_md_projection=False,
    )
    repo = SqliteRepository(str(db_path), embedding_dim=16)
    await repo.init_schema()
    fake_redis = FakeAsyncRedis()
    cache, lock = build_cache_and_lock(cfg, redis_client=fake_redis)

    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16, extractor=_entity_extractor),
        projector=UriProjector(str(tmp_path / "md"), enable_local_md=False),
        cache=cache,
        lock=lock,
    )

    monkeypatch.setattr(app_module.settings, "mode", "team")
    monkeypatch.setattr(app_module.settings, "api_key", "team-e2e-key")
    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context

    tenant_id = "acme"
    alice = RequestContext(tenant_id=tenant_id, user_id="alice", agent_id="claude", roles=["owner"])
    try:
        await engine.start()
        await engine.retain(
            alice,
            "team:sec",
            RetainRequest(content="Sensitive team memory to protect", visibility=Visibility.TEAM),
        )
        assert await engine.flush_buffer(alice, "team:sec", "alice") == 1
        await engine.update_profile(
            alice,
            "team:sec",
            "alice",
            ProfileUpdateRequest(static_facts=["Alice team profile"], merge=False),
        )
        assert (await engine.get_profile(alice, "team:sec", "alice")).static_facts == [
            "Alice team profile"
        ]
        pre_counts = await repo.preview_subject_erasure(alice, "team:sec", "alice")
        assert pre_counts["items"] == 1
        assert await cache.count_subject_keys(tenant_id, "team:sec", "alice") == 1

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://memohub-team",
        ) as client:
            # Unauthorized bob still receives 403 (never leaks 503 config status)
            unauth = await client.post(
                "/v1/subjects/alice/erasure",
                headers=_headers(tenant_id, "bob", roles="member", api_key="team-e2e-key"),
                json={"space_id": "team:sec", "dry_run": False},
            )
            assert unauth.status_code == 403

            # Authorized dry_run=true STILL succeeds without a signing key
            dry = await client.post(
                "/v1/subjects/alice/erasure",
                headers=_headers(tenant_id, "alice", roles="owner", api_key="team-e2e-key"),
                json={"space_id": "team:sec", "dry_run": True},
            )
            assert dry.status_code == 200
            assert dry.json()["preview"]["db_counts"]["items"] == 1

            # Authorized dry_run=false MUST fail fast with 503 BEFORE any mutation
            fail_resp = await client.post(
                "/v1/subjects/alice/erasure",
                headers=_headers(tenant_id, "alice", roles="owner", api_key="team-e2e-key"),
                json={"space_id": "team:sec", "dry_run": False, "reason": "gdpr"},
            )
            assert fail_resp.status_code == 503, fail_resp.text
            assert "MEMOHUB_ERASURE_CERT_SIGNING_KEY" in fail_resp.json()["detail"]

            # Malformed KMS master key also fails fast with 503 BEFORE any mutation
            cfg.kms_master_key = "not-a-valid-hex-or-base64-secret-key"
            bad_kms_resp = await client.post(
                "/v1/subjects/alice/erasure",
                headers=_headers(tenant_id, "alice", roles="owner", api_key="team-e2e-key"),
                json={"space_id": "team:sec", "dry_run": False},
            )
            assert bad_kms_resp.status_code == 503
            assert "not-a-valid-hex-or-base64-secret-key" not in bad_kms_resp.text

        # Confirm 100% of Alice's DB rows, cache keys, and erasure_requests remain untouched
        post_counts = await repo.preview_subject_erasure(alice, "team:sec", "alice")
        assert post_counts == pre_counts
        assert await cache.count_subject_keys(tenant_id, "team:sec", "alice") == 1
        assert await repo.list_erasure_requests(alice) == []
    finally:
        app.dependency_overrides.clear()
        await engine.stop()
        await engine.aclose()
        await repo.close()


# ---------------------------------------------------------------------------
# 3. Full Crypto-Erasure, Independent Post-Scan, Zero-PII Audit & Tamper Check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e2e_full_crypto_erasure_post_scan_zero_pii_audit_and_tamper_detection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full RTBF erasure shreds DEK, verifies 0 residue across all stores, zero PII, tamper=True."""
    db_path = tmp_path / "m2_full.db"
    md_dir = tmp_path / "md_full"
    subject_id = "alice_pii_secret_99"
    tenant_id = "t_m2_full"

    cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(db_path),
        embedding_dim=16,
        buffer_turns=10,
        enable_redis=True,
        redis_url="redis://127.0.0.1:6379/0",
        enable_archive=True,
        kms_master_key=_MASTER_HEX,
        kms_key_id="kek-m2-full",
        erasure_cert_signing_key=_CERT_SECRET,
        md_export_dir=str(md_dir),
        enable_md_projection=True,
    )
    repo = SqliteRepository(str(db_path), embedding_dim=16)
    await repo.init_schema()
    fake_redis = FakeAsyncRedis()
    cache, lock = build_cache_and_lock(cfg, redis_client=fake_redis)
    s3_store, s3_calls, archive = _make_inmemory_s3()
    kms = LocalMasterKeyProvider(_MASTER_HEX, kek_id="kek-m2-full")

    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16, extractor=_entity_extractor),
        projector=UriProjector(str(md_dir), enable_local_md=True),
        cache=cache,
        lock=lock,
        kms=kms,
        archive=archive,
    )

    monkeypatch.setattr(app_module.settings, "mode", "personal")
    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context

    try:
        await engine.start()
        seeded = await _seed_rich_subject_state(
            engine,
            repo,
            tenant_id=tenant_id,
            subject_id=subject_id,
            team_space="team:rtbf",
        )
        subj_ctx = seeded["subject_ctx"]
        bob_ctx = seeded["bob_ctx"]

        # Capture pre-erasure active DEK id, blobs, and raw ciphertext backup copy
        pre_key_ids = await repo.list_active_subject_key_ids(subj_ctx, subject_id)
        assert len(pre_key_ids) == 1
        orig_key_id = pre_key_ids[0]
        pre_blobs = await repo.list_subject_archive_blobs(subj_ctx, None, subject_id)
        assert len(pre_blobs) >= 3
        saved_blob = pre_blobs[0]
        saved_ciphertext = s3_store[saved_blob.object_key]
        assert saved_ciphertext.startswith(b"MHA1")

        # Count preview before executing
        preview = await engine.preview_erasure(subj_ctx, None, subject_id)
        assert preview.total_affected > 0
        assert preview.md_files >= 5
        assert preview.redis_cache_keys >= 2

        s3_calls.clear()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://memohub-test",
        ) as client:
            # 1. Execute full Right-to-be-Forgotten erasure with signed deletion certificate
            exec_resp = await client.post(
                f"/v1/subjects/{subject_id}/erasure",
                headers=_headers(tenant_id, subject_id, roles="owner"),
                json={"dry_run": False, "reason": "gdpr_art17_full"},
            )
            assert exec_resp.status_code == 200, exec_resp.text
            exec_body = exec_resp.json()
            assert exec_body["dry_run"] is False
            assert exec_body["space_id"] is None
            expected_hash = compute_subject_key_hash(tenant_id, subject_id)
            assert exec_body["subject_id_hash"] == expected_hash
            request_id = exec_body["request_id"]
            assert isinstance(request_id, str) and request_id.startswith("erase_")

            # Verify erased counts match preview parity
            erased = exec_body["erased"]
            assert erased["items"] == preview.db_counts["items"]
            assert erased["sources"] == preview.db_counts["sources"]
            assert erased["profiles"] == preview.db_counts["profiles"]
            assert erased["slots"] == preview.db_counts["slots"]
            assert erased["reviews"] == preview.db_counts["reviews"]
            assert erased["archive_blobs"] == preview.db_counts["archive_blobs"]
            assert erased["destroyed_keys"] == 1
            assert erased["md_files"] == preview.md_files
            assert erased["archived_objects_deleted"] == len(pre_blobs)

            # Verify independent post-scan reports ZERO residue across every single layer
            post_scan = exec_body["post_scan"]
            assert post_scan["verified_zero"] is True
            assert post_scan["total_residue"] == 0
            assert post_scan["active_subject_keys_residue"] == 0
            assert post_scan["redis_cache_keys_residue"] == 0
            assert post_scan["s3_archive_objects_residue"] == 0
            assert post_scan["md_files_residue"] == 0
            assert all(v == 0 for v in post_scan["db_residue"].values())

            # Confirm S3 DELETE and post-scan HEAD were actually invoked for every blob
            head_keys = {k for method, k in s3_calls if method == "HEAD"}
            del_keys = {k for method, k in s3_calls if method == "DELETE"}
            for blob in pre_blobs:
                assert blob.object_key in del_keys
                assert blob.object_key in head_keys
                assert blob.object_key not in s3_store

            # Confirm Personal .md directory completely removed
            assert not (md_dir / "personal" / subject_id).exists()

            # Verify certificate fields
            cert = exec_body["certificate"]
            assert cert["request_id"] == request_id
            assert cert["tenant_id"] == tenant_id
            assert cert["space_id"] is None
            assert cert["subject_id_hash"] == expected_hash
            assert cert["status"] == "completed"
            assert cert["destroyed_key_ids"] == [orig_key_id]
            assert cert["key_destroyed"] is True
            assert cert["signature_algorithm"] == "hmac-sha256"
            assert cert["signing_key_id"] == "erasure-hmac-v1"
            assert len(cert["certificate_sha256"]) == 64
            assert len(cert["signature"]) == 64

            # 2. ZERO plaintext subject_id in response JSON, certificate JSON, AND entire SQLite row
            assert subject_id not in json.dumps(exec_body, ensure_ascii=False)
            assert subject_id not in json.dumps(cert, ensure_ascii=False)

            conn = sqlite3.connect(str(db_path))
            try:
                raw_row = conn.execute(
                    "SELECT * FROM erasure_requests WHERE id = ?", (request_id,)
                ).fetchone()
                assert raw_row is not None
                row_text = "\n".join(str(col) for col in raw_row)
                assert subject_id not in row_text, (
                    f"Plaintext subject_id leaked in DB row: {row_text}"
                )
                assert expected_hash in row_text
            finally:
                conn.close()

            # 3. Crypto-Shredding proof: old S3 ciphertext copy is permanently undecryptable
            shredded_key_rec = await repo.get_subject_key_by_id(subj_ctx, orig_key_id)
            assert shredded_key_rec is not None
            assert shredded_key_rec.status == SubjectKeyStatus.DESTROYED
            assert shredded_key_rec.wrapped_dek == ""
            assert shredded_key_rec.dek_nonce == ""
            with pytest.raises(CryptoShreddedError):
                await kms.unwrap_dek(
                    shredded_key_rec,
                    expected_tenant_id=tenant_id,
                    expected_subject_id_hash=expected_hash,
                )

            # 4. Audit GET / list / :verify & strict tenant/user ACL isolation
            for hdrs in (
                _headers(tenant_id, subject_id, roles="owner"),
                _headers(tenant_id, "dpo_admin", roles="admin"),
            ):
                list_resp = await client.get("/v1/erasure-requests", headers=hdrs)
                assert list_resp.status_code == 200, list_resp.text
                req_ids = [r["id"] for r in list_resp.json()["requests"]]
                assert req_ids == [request_id]
                assert subject_id not in list_resp.text

                get_resp = await client.get(f"/v1/erasure-requests/{request_id}", headers=hdrs)
                assert get_resp.status_code == 200, get_resp.text
                assert get_resp.json()["id"] == request_id
                assert get_resp.json()["destroyed_key_ids"] == [orig_key_id]
                assert subject_id not in get_resp.text

                verify_resp = await client.post(
                    f"/v1/erasure-requests/{request_id}:verify", headers=hdrs
                )
                assert verify_resp.status_code == 200, verify_resp.text
                v_body = verify_resp.json()
                assert v_body["request_id"] == request_id
                assert v_body["valid"] is True
                assert v_body["tampered"] is False
                assert v_body["verified_zero_residue"] is True
                assert v_body["signature_algorithm"] == "hmac-sha256"
                assert v_body["signing_key_id"] == "erasure-hmac-v1"

            # Unauthorized Bob & cross-tenant callers MUST receive 404 / empty list
            for unauth_hdrs in (
                _headers(tenant_id, "bob", roles="member"),
                _headers("other_tenant", subject_id, roles="owner"),
                _headers("other_tenant", "dpo_admin", roles="admin"),
            ):
                unauth_list = await client.get("/v1/erasure-requests", headers=unauth_hdrs)
                assert unauth_list.status_code == 200
                assert unauth_list.json()["requests"] == []

                unauth_get = await client.get(
                    f"/v1/erasure-requests/{request_id}", headers=unauth_hdrs
                )
                assert unauth_get.status_code == 404

                unauth_verify = await client.post(
                    f"/v1/erasure-requests/{request_id}:verify", headers=unauth_hdrs
                )
                assert unauth_verify.status_code == 404

            # Bob's own data in team:rtbf remains completely unharmed
            bob_items = await repo.list_by_uri(bob_ctx, "team:rtbf", "mem://")
            assert any("Bob shared sprint milestone" in m.text for m in bob_items)

            # Immutability: subsequent erasure MUST NOT delete existing erasure_requests rows
            second_exec = await client.post(
                f"/v1/subjects/{subject_id}/erasure",
                headers=_headers(tenant_id, subject_id, roles="owner"),
                json={"dry_run": False, "reason": "repeat_check"},
            )
            assert second_exec.status_code == 200
            second_req_id = second_exec.json()["request_id"]
            assert second_req_id != request_id
            list_after_repeat = await client.get(
                "/v1/erasure-requests",
                params={"space_id": "", "limit": 10},
                headers=_headers(tenant_id, subject_id, roles="owner"),
            )
            assert list_after_repeat.status_code == 200
            assert {r["id"] for r in list_after_repeat.json()["requests"]} == {
                request_id,
                second_req_id,
            }
            list_limited = await client.get(
                "/v1/erasure-requests",
                params={"limit": 1},
                headers=_headers(tenant_id, "dpo_admin", roles="admin"),
            )
            assert list_limited.status_code == 200
            assert len(list_limited.json()["requests"]) == 1

            # 5. Tamper with certificate_json in SQLite -> :verify MUST catch tampered=True
            conn = sqlite3.connect(str(db_path))
            try:
                raw_cert_json = conn.execute(
                    "SELECT certificate_json FROM erasure_requests WHERE id = ?",
                    (request_id,),
                ).fetchone()[0]
                tampered_obj = json.loads(raw_cert_json)
                tampered_obj["reason"] = "tampered_by_attacker"
                conn.execute(
                    "UPDATE erasure_requests SET certificate_json = ? WHERE id = ?",
                    (json.dumps(tampered_obj, ensure_ascii=False), request_id),
                )
                conn.commit()
            finally:
                conn.close()

            tampered_verify = await client.post(
                f"/v1/erasure-requests/{request_id}:verify",
                headers=_headers(tenant_id, "dpo_admin", roles="admin"),
            )
            assert tampered_verify.status_code == 200, tampered_verify.text
            t_body = tampered_verify.json()
            assert t_body["request_id"] == request_id
            assert t_body["valid"] is False
            assert t_body["tampered"] is True
            assert t_body["verified_zero_residue"] is False
    finally:
        app.dependency_overrides.clear()
        await engine.stop()
        await engine.aclose()
        await repo.close()


# ---------------------------------------------------------------------------
# 4. Partial Space Erasure Preserves DEK + Independent Post-Scan Catches S3 Residue
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e2e_partial_space_erasure_preserves_key_and_post_scan_detects_s3_residue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Space-scoped erasure preserves shared DEK while personal blob exists; S3 leak fails scan."""
    db_path = tmp_path / "m2_partial.db"
    md_dir = tmp_path / "md_partial"
    subject_id = "alice_partial_88"
    tenant_id = "t_m2_partial"

    cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(db_path),
        embedding_dim=16,
        buffer_turns=10,
        enable_archive=True,
        kms_master_key=_MASTER_HEX,
        kms_key_id="kek-m2-part",
        erasure_cert_signing_key="",  # exercise KMS-derived key in personal/team
        md_export_dir=str(md_dir),
        enable_md_projection=True,
    )
    repo = SqliteRepository(str(db_path), embedding_dim=16)
    await repo.init_schema()
    blocked_keys: set[str] = set()
    s3_store, _calls, archive = _make_inmemory_s3(block_delete_keys=blocked_keys)
    kms = LocalMasterKeyProvider(_MASTER_HEX, kek_id="kek-m2-part")

    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16, extractor=_entity_extractor),
        projector=UriProjector(str(md_dir), enable_local_md=True),
        kms=kms,
        archive=archive,
    )

    monkeypatch.setattr(app_module.settings, "mode", "personal")
    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context

    try:
        await engine.start()
        seeded = await _seed_rich_subject_state(
            engine,
            repo,
            tenant_id=tenant_id,
            subject_id=subject_id,
            team_space="team:part",
            seed_personal=True,
            seed_bob=False,
        )
        subj_ctx = seeded["subject_ctx"]

        # 1. Admin erases ONLY team:part -> DEK must stay active because personal blob remains
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://memohub-test",
        ) as client:
            part_resp = await client.post(
                f"/v1/subjects/{subject_id}/erasure",
                headers=_headers(tenant_id, "dpo_admin", roles="admin"),
                json={"space_id": "team:part", "dry_run": False, "reason": "team_offboard"},
            )
            assert part_resp.status_code == 200, part_resp.text
            part_body = part_resp.json()
            assert part_body["post_scan"]["verified_zero"] is True
            assert part_body["certificate"]["key_destroyed"] is False
            assert part_body["certificate"]["destroyed_key_ids"] == []
            assert part_body["certificate"]["signing_key_id"] == "kms-derived:kek-m2-part"
            assert part_body["certificate"]["requested_by"] == "dpo_admin"
            assert subject_id not in json.dumps(part_body, ensure_ascii=False)

            # Verify KMS-derived certificate passes :verify and space_id filtering works
            part_req_id = part_body["request_id"]
            filtered_list = await client.get(
                "/v1/erasure-requests",
                params={"space_id": "team:part"},
                headers=_headers(tenant_id, "dpo_admin", roles="admin"),
            )
            assert filtered_list.status_code == 200
            assert [r["id"] for r in filtered_list.json()["requests"]] == [part_req_id]
            other_space_list = await client.get(
                "/v1/erasure-requests",
                params={"space_id": "team:nonexistent"},
                headers=_headers(tenant_id, "dpo_admin", roles="admin"),
            )
            assert other_space_list.status_code == 200
            assert other_space_list.json()["requests"] == []
            part_verify = await client.post(
                f"/v1/erasure-requests/{part_req_id}:verify",
                headers=_headers(tenant_id, subject_id, roles="owner"),
            )
            assert part_verify.status_code == 200
            assert part_verify.json()["valid"] is True
            assert part_verify.json()["signing_key_id"] == "kms-derived:kek-m2-part"

            # Personal archived source is STILL transparently decryptable!
            pers_items = await repo.list_by_uri(subj_ctx, f"personal:{subject_id}", "mem://")
            assert pers_items
            prov = await engine.get_provenance(subj_ctx, pers_items[0].id)
            assert any("Personal private journal entry" in s.content for s in prov)

            # 2. Simulate stubborn S3 blob during final erasure -> post-scan MUST detect residue
            remaining_blobs = await repo.list_subject_archive_blobs(subj_ctx, None, subject_id)
            assert len(remaining_blobs) == 1
            blocked_keys.add(remaining_blobs[0].object_key)

            final_resp = await client.post(
                f"/v1/subjects/{subject_id}/erasure",
                headers=_headers(tenant_id, subject_id, roles="owner"),
                json={"dry_run": False, "reason": "final_rtbf"},
            )
            assert final_resp.status_code == 200, final_resp.text
            final_body = final_resp.json()
            assert final_body["post_scan"]["s3_archive_objects_residue"] == 1
            assert final_body["post_scan"]["total_residue"] == 1
            assert final_body["post_scan"]["verified_zero"] is False
            assert final_body["certificate"]["status"] == "failed"
            assert final_body["certificate"]["key_destroyed"] is True
            assert len(final_body["certificate"]["destroyed_key_ids"]) == 1

            # Honest failure certificate is still cryptographically valid & untampered
            final_verify = await client.post(
                f"/v1/erasure-requests/{final_body['request_id']}:verify",
                headers=_headers(tenant_id, "dpo_admin", roles="admin"),
            )
            assert final_verify.status_code == 200
            fv = final_verify.json()
            assert fv["valid"] is True
            assert fv["tampered"] is False
            assert fv["verified_zero_residue"] is False
            assert remaining_blobs[0].object_key in s3_store
    finally:
        app.dependency_overrides.clear()
        await engine.stop()
        await engine.aclose()
        await repo.close()


# ---------------------------------------------------------------------------
# 5. Real MCP ClientSession End-to-End: memory_forget + memory_erasure_certificate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e2e_mcp_client_memory_forget_dry_run_certificate_and_verify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real MCP ClientSession over ASGI exercises dry_run, certificate issuance, list/get/verify."""
    db_path = tmp_path / "m2_mcp_e2e.db"
    md_dir = tmp_path / "md_mcp"
    subject_id = "alice_mcp_secret_77"

    cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(db_path),
        embedding_dim=16,
        buffer_turns=10,
        erasure_cert_signing_key="",  # exercise personal-local-v1 signing
        kms_master_key="",
        md_export_dir=str(md_dir),
        enable_md_projection=True,
    )
    repo = SqliteRepository(str(db_path), embedding_dim=16)
    await repo.init_schema()
    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16, extractor=_entity_extractor),
        projector=UriProjector(str(md_dir), enable_local_md=True),
    )

    monkeypatch.setattr(app_module.settings, "mode", "personal")
    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context

    mcp_cfg = mcp_server_mod.McpServerConfig(
        base_url="http://memohub-mcp-e2e",
        tenant_id="local",
        default_space=f"personal:{subject_id}",
        default_user=subject_id,
        agent_id="mcp-e2e",
    )
    mcp_server = mcp_server_mod.create_mcp_server(
        mcp_cfg,
        client_factory=lambda timeout_s: httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=mcp_cfg.base_url,
            timeout=timeout_s,
        ),
    )

    try:
        await engine.start()
        async with _open_mcp_client(mcp_server) as session:
            # 1. Retain memory through MCP & flush
            ret = await session.call_tool(
                "memory_retain",
                {"content": "STATIC: MCP user prefers strict GDPR compliance"},
            )
            assert _parse_mcp_payload(ret)["status"] == "accepted"
            ctx = RequestContext(
                tenant_id="local", user_id=subject_id, agent_id="mcp-e2e", roles=["owner"]
            )
            assert await engine.flush_buffer(ctx, f"personal:{subject_id}", subject_id) == 1

            # 2. memory_forget(dry_run=True) -> non-zero preview, zero mutations
            dry_res = await session.call_tool(
                "memory_forget",
                {"subject_id": subject_id, "dry_run": True, "reason": "mcp_preview"},
            )
            dry_payload = _parse_mcp_payload(dry_res)
            assert dry_payload["dry_run"] is True
            assert dry_payload["preview"]["db_counts"]["items"] >= 1
            assert dry_payload["preview"]["md_files"] >= 1
            assert dry_payload["certificate"] is None

            # Confirm data still present
            prof_res = await session.call_tool("memory_profile", {})
            prof_payload = _parse_mcp_payload(prof_res)
            assert any("strict GDPR compliance" in f for f in prof_payload["static_facts"])

            # 3. memory_forget(issue_certificate=True) -> full erasure + signed personal-local-v1
            erase_res = await session.call_tool(
                "memory_forget",
                {
                    "subject_id": subject_id,
                    "issue_certificate": True,
                    "reason": "mcp_gdpr_erasure",
                },
            )
            erase_payload = _parse_mcp_payload(erase_res)
            assert erase_payload["dry_run"] is False
            assert erase_payload["post_scan"]["verified_zero"] is True
            assert erase_payload["post_scan"]["total_residue"] == 0
            assert erase_payload["certificate"]["signing_key_id"] == "personal-local-v1"
            assert subject_id not in json.dumps(erase_payload, ensure_ascii=False)
            req_id = erase_payload["request_id"]
            assert req_id.startswith("erase_")

            # 4. memory_erasure_certificate list -> get -> verify
            list_res = await session.call_tool("memory_erasure_certificate", {"limit": 10})
            list_payload = _parse_mcp_payload(list_res)
            assert [r["id"] for r in list_payload["requests"]] == [req_id]

            get_res = await session.call_tool(
                "memory_erasure_certificate", {"request_id": req_id}
            )
            get_payload = _parse_mcp_payload(get_res)
            assert get_payload["id"] == req_id
            assert subject_id not in json.dumps(get_payload, ensure_ascii=False)

            verify_res = await session.call_tool(
                "memory_erasure_certificate", {"request_id": req_id, "verify": True}
            )
            verify_payload = _parse_mcp_payload(verify_res)
            assert verify_payload["request_id"] == req_id
            assert verify_payload["valid"] is True
            assert verify_payload["tampered"] is False
            assert verify_payload["verified_zero_residue"] is True
            assert verify_payload["signing_key_id"] == "personal-local-v1"
    finally:
        app.dependency_overrides.clear()
        await engine.stop()
        await engine.aclose()
        await repo.close()


# ---------------------------------------------------------------------------
# 6. Backward Compatibility: DELETE /v1/subjects/{subject_id}/erasure default
# ---------------------------------------------------------------------------


def test_delete_erasure_default_backward_compatible_sync_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DELETE /v1/subjects/{id}/erasure without dry_run keeps dry_run=False & exact erasure."""
    import asyncio

    db_path = tmp_path / "m2_compat.db"
    cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(db_path),
        embedding_dim=16,
        enable_md_projection=False,
    )
    repo = SqliteRepository(str(db_path), embedding_dim=16)
    asyncio.run(repo.init_schema())
    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16),
        projector=UriProjector(str(tmp_path / "md"), enable_local_md=False),
    )

    monkeypatch.setattr(app_module.settings, "mode", "personal")
    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context

    try:
        with TestClient(app) as client:
            hdrs = _headers("local", "alice", roles="owner")
            r = client.post(
                "/v1/spaces/personal:alice/retain",
                headers=hdrs,
                json={"content": "Legacy delete compat memory", "visibility": "private"},
            )
            assert r.status_code == 202
            del_r = client.delete("/v1/subjects/alice/erasure", headers=hdrs)
            assert del_r.status_code == 200
            body = del_r.json()
            assert body["subject_id"] == "alice"
            assert body["dry_run"] is False
            assert body["erased"]["sources"] == 1
    finally:
        app.dependency_overrides.clear()
        asyncio.run(engine.aclose())
        asyncio.run(repo.close())


# ---------------------------------------------------------------------------
# 7. Zero Plaintext PII on personal:{subject_id} Space & Unredacted Reason
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e2e_personal_space_and_reason_redact_all_plaintext_subject_pii(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Canonical personal:{subject_id} and PII-bearing reason MUST never persist plaintext PII."""
    db_path = tmp_path / "m2_personal_pii.db"
    md_dir = tmp_path / "md_personal_pii"
    subject_id = "alice_pii_personal_99"
    phone_pii = "13800138000"
    tenant_id = "t_m2_pii"
    expected_hash = compute_subject_key_hash(tenant_id, subject_id)
    expected_audit_space = f"personal:sha256:{expected_hash}"

    cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(db_path),
        embedding_dim=16,
        buffer_turns=10,
        erasure_cert_signing_key=_CERT_SECRET,
        md_export_dir=str(md_dir),
        enable_md_projection=True,
    )
    repo = SqliteRepository(str(db_path), embedding_dim=16)
    await repo.init_schema()
    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16, extractor=_entity_extractor),
        projector=UriProjector(str(md_dir), enable_local_md=True),
    )

    monkeypatch.setattr(app_module.settings, "mode", "personal")
    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context

    subj_ctx = RequestContext(
        tenant_id=tenant_id, user_id=subject_id, agent_id="claude", roles=["owner"]
    )
    personal_space = f"personal:{subject_id}"
    try:
        await engine.start()
        await engine.retain(
            subj_ctx,
            personal_space,
            RetainRequest(
                content="STATIC: Private personal preference",
                visibility=Visibility.PRIVATE,
            ),
        )
        assert await engine.flush_buffer(subj_ctx, personal_space, subject_id) == 1

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://memohub-test",
        ) as client:
            # 1. dry_run preview on personal:{subject_id} also redacts space_id in response
            dry_resp = await client.post(
                f"/v1/subjects/{subject_id}/erasure",
                headers=_headers(tenant_id, subject_id, roles="owner"),
                json={
                    "space_id": personal_space,
                    "dry_run": True,
                    "reason": f"erase {subject_id} {phone_pii}",
                },
            )
            assert dry_resp.status_code == 200, dry_resp.text
            dry_body = dry_resp.json()
            assert dry_body["space_id"] == expected_audit_space
            assert dry_body["preview"]["space_id"] == expected_audit_space
            assert dry_body["preview"]["db_counts"]["items"] == 1
            assert dry_body["preview"]["md_files"] >= 1
            assert subject_id not in json.dumps(dry_body, ensure_ascii=False)

            # 2. Full erasure on personal:{subject_id} with raw PII in reason
            exec_resp = await client.post(
                f"/v1/subjects/{subject_id}/erasure",
                headers=_headers(tenant_id, subject_id, roles="owner"),
                json={
                    "space_id": personal_space,
                    "dry_run": False,
                    "reason": f"erase {subject_id} {phone_pii}",
                },
            )
            assert exec_resp.status_code == 200, exec_resp.text
            exec_body = exec_resp.json()
            req_id = exec_body["request_id"]
            assert exec_body["space_id"] == expected_audit_space
            assert exec_body["post_scan"]["verified_zero"] is True
            assert exec_body["post_scan"]["md_files_residue"] == 0
            assert not (md_dir / "personal" / subject_id).exists()

            cert = exec_body["certificate"]
            assert cert["space_id"] == expected_audit_space
            assert "[REDACTED_SUBJECT]" in cert["reason"]
            assert subject_id not in json.dumps(exec_body, ensure_ascii=False)
            assert phone_pii not in json.dumps(exec_body, ensure_ascii=False)
            assert subject_id not in json.dumps(cert, ensure_ascii=False)
            assert phone_pii not in json.dumps(cert, ensure_ascii=False)

            # 3. Entire SQLite erasure_requests row MUST contain ZERO subject_id or phone PII
            conn = sqlite3.connect(str(db_path))
            try:
                raw_row = conn.execute(
                    "SELECT * FROM erasure_requests WHERE id = ?", (req_id,)
                ).fetchone()
                assert raw_row is not None
                row_text = "\n".join(str(col) for col in raw_row)
                assert subject_id not in row_text, f"subject_id leaked: {row_text}"
                assert phone_pii not in row_text, f"phone PII leaked: {row_text}"
                assert expected_audit_space in row_text
            finally:
                conn.close()

            # 4. Listing by raw personal:{subject_id} OR redacted personal:sha256:{hash} matches
            for query_space in (personal_space, expected_audit_space):
                for hdrs in (
                    _headers(tenant_id, subject_id, roles="owner"),
                    _headers(tenant_id, "dpo_admin", roles="admin"),
                ):
                    lst = await client.get(
                        "/v1/erasure-requests",
                        params={"space_id": query_space},
                        headers=hdrs,
                    )
                    assert lst.status_code == 200, lst.text
                    assert [r["id"] for r in lst.json()["requests"]] == [req_id]
                    assert subject_id not in lst.text
                    assert phone_pii not in lst.text

            # 5. :verify passes with valid=True, tampered=False, verified_zero_residue=True
            ver = await client.post(
                f"/v1/erasure-requests/{req_id}:verify",
                headers=_headers(tenant_id, "dpo_admin", roles="admin"),
            )
            assert ver.status_code == 200, ver.text
            assert ver.json()["valid"] is True
            assert ver.json()["tampered"] is False
            assert ver.json()["verified_zero_residue"] is True
    finally:
        app.dependency_overrides.clear()
        await engine.stop()
        await engine.aclose()
        await repo.close()


# ---------------------------------------------------------------------------
# 8. Disabled Archive 503 Guard & Transient S3 DELETE 502 Lossless Retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e2e_disabled_archive_503_guard_and_transient_s3_delete_502_lossless_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Existing cold blobs fail fast 503 if archive disabled; S3 502 keeps DB intact for retry."""
    db_path = tmp_path / "m2_s3_safety.db"
    subject_id = "alice_s3_guard_55"
    tenant_id = "t_m2_s3"
    team_space = "team:s3_guard"

    cfg_enabled = Settings(
        _env_file=None,
        mode="team",
        api_key="s3-guard-key",
        sqlite_path=str(db_path),
        embedding_dim=16,
        buffer_turns=10,
        enable_archive=True,
        kms_master_key=_MASTER_HEX,
        kms_key_id="kek-s3-guard",
        erasure_cert_signing_key=_CERT_SECRET,
        enable_md_projection=False,
    )
    repo = SqliteRepository(str(db_path), embedding_dim=16)
    await repo.init_schema()
    fail_delete_keys: set[str] = set()
    s3_store, _s3_calls, archive = _make_inmemory_s3(fail_delete_keys=fail_delete_keys)
    kms = LocalMasterKeyProvider(_MASTER_HEX, kek_id="kek-s3-guard")

    engine_enabled = MemoHubEngine(
        cfg=cfg_enabled,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16, extractor=_entity_extractor),
        projector=UriProjector(str(tmp_path / "md"), enable_local_md=False),
        kms=kms,
        archive=archive,
    )

    cfg_disabled = Settings(
        _env_file=None,
        mode="team",
        api_key="s3-guard-key",
        sqlite_path=str(db_path),
        embedding_dim=16,
        buffer_turns=10,
        enable_archive=False,
        erasure_cert_signing_key=_CERT_SECRET,
        enable_md_projection=False,
    )
    engine_disabled = MemoHubEngine(
        cfg=cfg_disabled,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=FakeModelRouter(dim=16, extractor=_entity_extractor),
        projector=UriProjector(str(tmp_path / "md"), enable_local_md=False),
    )

    monkeypatch.setattr(app_module.settings, "mode", "team")
    monkeypatch.setattr(app_module.settings, "api_key", "s3-guard-key")
    app.dependency_overrides[get_request_context] = _header_request_context

    admin_ctx = RequestContext(
        tenant_id=tenant_id, user_id="dpo_admin", agent_id="claude", roles=["admin"]
    )
    subj_ctx = RequestContext(
        tenant_id=tenant_id, user_id=subject_id, agent_id="claude", roles=["owner"]
    )

    try:
        await engine_enabled.start()
        await repo.ensure_space(
            admin_ctx,
            SpaceRecord(
                id=team_space,
                tenant_id=tenant_id,
                kind=SpaceKind.TEAM,
                owner_id="dpo_admin",
                default_visibility=Visibility.TEAM,
            ),
        )
        await engine_enabled.grant_acl(
            admin_ctx,
            team_space,
            AclGrantRequest(principal_id=subject_id, permission=AclPermission.WRITE),
        )
        await engine_enabled.retain(
            subj_ctx,
            team_space,
            RetainRequest(content="Archived note alpha for S3 safety", visibility=Visibility.TEAM),
        )
        await engine_enabled.retain(
            subj_ctx,
            team_space,
            RetainRequest(content="Archived note beta for S3 safety", visibility=Visibility.TEAM),
        )
        assert await engine_enabled.flush_buffer(subj_ctx, team_space, subject_id) == 2
        arch = await engine_enabled.archive_space_sources(
            admin_ctx, team_space, ArchiveRequest(older_than_days=0)
        )
        assert arch.archived_count == 2
        blobs = await repo.list_subject_archive_blobs(subj_ctx, team_space, subject_id)
        assert len(blobs) == 2
        assert len(s3_store) == 2
        pre_counts = await repo.preview_subject_erasure(subj_ctx, team_space, subject_id)

        hdrs = _headers(tenant_id, subject_id, roles="owner", api_key="s3-guard-key")

        # Part A: With enable_archive=False, BOTH POST and DELETE fail fast 503 BEFORE DB mutation
        app.dependency_overrides[get_engine] = lambda: engine_disabled
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://memohub-team",
        ) as client:
            post_503 = await client.post(
                f"/v1/subjects/{subject_id}/erasure",
                headers=hdrs,
                json={"space_id": team_space, "dry_run": False, "reason": "gdpr"},
            )
            assert post_503.status_code == 503, post_503.text
            assert "MEMOHUB_ENABLE_ARCHIVE=false" in post_503.json()["detail"]

            del_503 = await client.delete(
                f"/v1/subjects/{subject_id}/erasure",
                params={"space_id": team_space},
                headers=hdrs,
            )
            assert del_503.status_code == 503, del_503.text

        # Confirm zero DB/S3/DEK mutations and zero false certificates issued
        assert await repo.preview_subject_erasure(subj_ctx, team_space, subject_id) == pre_counts
        assert len(s3_store) == 2
        assert await repo.list_erasure_requests(admin_ctx) == []

        # Part B: Transient S3 500 on 2nd blob returns 502 & preserves DB pointers for clean retry
        app.dependency_overrides[get_engine] = lambda: engine_enabled
        fail_delete_keys.add(blobs[1].object_key)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://memohub-team",
        ) as client:
            fail_502 = await client.post(
                f"/v1/subjects/{subject_id}/erasure",
                headers=hdrs,
                json={"space_id": team_space, "dry_run": False, "reason": "gdpr_retry"},
            )
            assert fail_502.status_code == 502, fail_502.text

            # DB cold_archive_blobs, items, and active DEK MUST still be 100% intact for retry!
            assert (
                await repo.preview_subject_erasure(subj_ctx, team_space, subject_id)
                == pre_counts
            )
            assert len(await repo.list_subject_archive_blobs(subj_ctx, team_space, subject_id)) == 2
            assert await repo.list_erasure_requests(admin_ctx) == []
            assert blobs[1].object_key in s3_store

            # Clear transient S3 fault and retry -> idempotent 404 + 204, 0 residue
            fail_delete_keys.clear()
            retry_ok = await client.post(
                f"/v1/subjects/{subject_id}/erasure",
                headers=hdrs,
                json={"space_id": team_space, "dry_run": False, "reason": "gdpr_retry"},
            )
            assert retry_ok.status_code == 200, retry_ok.text
            retry_body = retry_ok.json()
            assert retry_body["post_scan"]["verified_zero"] is True
            assert retry_body["post_scan"]["total_residue"] == 0
            assert retry_body["post_scan"]["s3_archive_objects_residue"] == 0
            assert retry_body["certificate"]["status"] == "completed"
            assert retry_body["certificate"]["key_destroyed"] is True
            non_cert_objects = {
                k: v for k, v in s3_store.items() if "/certificates/" not in k
            }
            assert len(non_cert_objects) == 0
            assert len(s3_store) == 1
            assert retry_body["certificate"]["certificate_archive_uri"] is not None

            ver = await client.post(
                f"/v1/erasure-requests/{retry_body['request_id']}:verify",
                headers=hdrs,
            )
            assert ver.status_code == 200
            assert ver.json()["valid"] is True
            assert ver.json()["tampered"] is False
            assert ver.json()["verified_zero_residue"] is True
    finally:
        app.dependency_overrides.clear()
        await engine_enabled.stop()
        await engine_enabled.aclose()
        await engine_disabled.aclose()
        await repo.close()

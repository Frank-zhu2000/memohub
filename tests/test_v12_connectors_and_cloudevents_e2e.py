"""End-to-end TDD suite for v1.2-M2 connectors, watch/git ASGI sync & CloudEvents 1.0."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from httpx import ASGITransport, AsyncClient

from memohub.api.app import app, get_engine
from memohub.cli import build_parser
from memohub.config import Settings
from memohub.connectors import (
    ConnectorConnectionConfig,
    DirectoryWatchConnector,
    GitIngestConfig,
    GitIngestConnector,
    MemoHubConnectorClient,
    WatchConfig,
)
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.uri_projector import UriProjector
from memohub.models import (
    AclGrantRequest,
    AclPermission,
    FactType,
    LinkType,
    MemoryItem,
    MemoryLayer,
    MemoryStatus,
    RecallRequest,
    RequestContext,
    RetainRequest,
    ScopedApiKeyCreateRequest,
    SyncCursorUpsertRequest,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter


async def _make_engine(
    tmp_path: Path, *, webhook_signing_secret: str = ""
) -> tuple[MemoHubEngine, SqliteRepository, FakeModelRouter]:
    cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(tmp_path / "memohub.db"),
        md_export_dir=str(tmp_path / "md"),
        attachment_dir=str(tmp_path / "attachments"),
        embedding_dim=16,
        webhook_signing_secret=webhook_signing_secret,
    )
    repo = SqliteRepository(cfg.sqlite_path, embedding_dim=cfg.embedding_dim)
    await repo.init_schema()
    router = FakeModelRouter(dim=cfg.embedding_dim)
    engine = MemoHubEngine(
        cfg=cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=router,
        projector=UriProjector(cfg.md_export_dir, enable_local_md=True),
    )
    return engine, repo, router


def _sign_body(raw_body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


async def test_connector_security_zero_plaintext_team_anti_laundering_and_acl(
    tmp_path: Path,
) -> None:
    """Reject plaintext secrets (422), block member TEAM laundering (403), enforce ACL/scope."""
    engine, repo, _ = await _make_engine(tmp_path)
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        alice_hdr = {"X-Tenant-Id": "t1", "X-User-Id": "alice", "X-Roles": "owner"}
        bob_hdr = {"X-Tenant-Id": "t1", "X-User-Id": "bob", "X-Roles": "member"}
        t2_hdr = {"X-Tenant-Id": "t2", "X-User-Id": "alice", "X-Roles": "owner,admin"}
        alice_ctx = RequestContext(tenant_id="t1", user_id="alice", roles=["owner", "admin"])

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # 1. Plaintext credential_ref -> 422
            r_raw = await client.post(
                "/v1/spaces/team:eng/connectors",
                headers=alice_hdr,
                json={
                    "kind": "github",
                    "name": "bad-cred",
                    "visibility": "private",
                    "credential_ref": "ghp_plaintextsecret1234567890",
                },
            )
            assert r_raw.status_code == 422

            # 2. Secret key inside config dict -> 422
            r_cfg = await client.post(
                "/v1/spaces/team:eng/connectors",
                headers=alice_hdr,
                json={
                    "kind": "feishu",
                    "name": "bad-cfg",
                    "visibility": "private",
                    "config": {"app_secret": "raw-secret"},
                },
            )
            assert r_cfg.status_code == 422

            # 3. Valid env:<VAR> registration succeeds for space owner
            r_ok = await client.post(
                "/v1/spaces/team:eng/connectors",
                headers=alice_hdr,
                json={
                    "kind": "watch",
                    "name": "alice-docs",
                    "visibility": "private",
                    "credential_ref": "env:MEMOHUB_WATCH_TOKEN",
                    "uri_path": "mem://connectors/alice-docs/",
                },
            )
            assert r_ok.status_code == 200, r_ok.text
            conn_id = r_ok.json()["id"]
            assert r_ok.json()["credential_ref"] == "env:MEMOHUB_WATCH_TOKEN"

            # 4. Grant Bob space write ACL -> Bob STILL cannot create TEAM connector (403!)
            await engine.grant_acl(
                alice_ctx,
                "team:eng",
                AclGrantRequest(
                    principal_id="bob",
                    permission=AclPermission.WRITE,
                    resource_uri_prefix="mem://",
                ),
            )
            r_launder = await client.post(
                "/v1/spaces/team:eng/connectors",
                headers=bob_hdr,
                json={
                    "kind": "watch",
                    "name": "bob-launder",
                    "visibility": "team",
                },
            )
            assert r_launder.status_code == 403

            # 5. Cross-user & cross-tenant callers cannot see Alice's private connector
            r_bob_c = await client.get(f"/v1/connectors/{conn_id}", headers=bob_hdr)
            r_t2_c = await client.get(f"/v1/connectors/{conn_id}", headers=t2_hdr)
            assert r_bob_c.status_code == 404
            assert r_t2_c.status_code == 404

            # 6. Space-scoped API key for team:other cannot see team:eng connector
            other_key = await engine.create_scoped_api_key(
                alice_ctx,
                "team:other",
                ScopedApiKeyCreateRequest(name="other-ro", permissions=["read"]),
            )
            scoped_hdr = {
                "Authorization": f"Bearer {other_key.api_key}",
                "X-Tenant-Id": "t1",
                "X-User-Id": "alice",
                "X-Roles": "owner",
            }
            r_sc = await client.get(f"/v1/connectors/{conn_id}", headers=scoped_hdr)
            assert r_sc.status_code == 404
    finally:
        app.dependency_overrides.clear()
        await engine.stop()
        await engine.aclose()
        await repo.close()


async def test_directory_watch_connector_e2e_against_live_asgi_app(tmp_path: Path) -> None:
    """Real DirectoryWatchConnector syncs, skips unchanged, updates, and tombstones via ASGI."""
    engine, repo, _ = await _make_engine(tmp_path / "db")
    app.dependency_overrides[get_engine] = lambda: engine
    watch_dir = tmp_path / "workspace"
    watch_dir.mkdir()
    (watch_dir / "guide.md").write_text(
        "# Deployment Guide\n\nUse PostgreSQL 16 with FORCE RLS.\n", encoding="utf-8"
    )
    (watch_dir / "app.py").write_text("def run_worker() -> int:\n    return 42\n", encoding="utf-8")
    (watch_dir / ".env").write_text("MEMOHUB_API_KEY=do-not-sync\n", encoding="utf-8")
    (watch_dir / "private.key").write_text("PRIVATE KEY CONTENT\n", encoding="utf-8")

    client = MemoHubConnectorClient(
        ConnectorConnectionConfig(
            base_url="http://testserver",
            tenant_id="local",
            user_id="owner",
            agent_id="watch-cli",
            roles=("owner",),
        ),
        transport=ASGITransport(app=app),
    )
    connector = DirectoryWatchConnector(
        client,
        WatchConfig(
            root_dir=watch_dir,
            space_id="personal:owner",
            connector_name="local-docs",
            visibility=Visibility.PRIVATE,
        ),
    )
    try:
        ctx = RequestContext(tenant_id="local", user_id="owner", roles=["owner"])
        # 1. Initial sync ingests 2 files, excludes .env & private.key
        r1 = await connector.sync_once()
        assert r1.ingested_files == 2
        assert r1.skipped_unchanged == 0
        assert r1.tombstoned_files == 0
        assert r1.errors == []

        # Verify hybrid recall finds synced guide.md and never contains .env secret
        rec1 = await engine.recall(
            ctx,
            "personal:owner",
            RecallRequest(query="PostgreSQL 16 FORCE RLS", search_mode="hybrid"),
        )
        assert any("PostgreSQL 16" in c.text for c in rec1.resource_chunks)
        assert not any("do-not-sync" in c.text for c in rec1.resource_chunks)

        # 2. Unchanged rerun skips both files
        r2 = await connector.sync_once()
        assert r2.ingested_files == 0
        assert r2.skipped_unchanged == 2
        assert r2.tombstoned_files == 0

        # 3. Delete guide.md -> tombstones cursor & removes linked RAG resource
        (watch_dir / "guide.md").unlink()
        r3 = await connector.sync_once()
        assert r3.tombstoned_files == 1
        assert r3.errors == []

        rec3 = await engine.recall(
            ctx,
            "personal:owner",
            RecallRequest(query="PostgreSQL 16 FORCE RLS", search_mode="hybrid"),
        )
        assert not any("PostgreSQL 16" in c.text for c in rec3.resource_chunks)
    finally:
        await client.aclose()
        app.dependency_overrides.clear()
        await engine.stop()
        await engine.aclose()
        await repo.close()


async def test_tombstone_cascades_l1_invalidation_and_retraction_of_derived_l2_observation(
    tmp_path: Path,
) -> None:
    """Tombstoning a cursor linked to source_id invalidates L1 memory & retracts L2 observation."""
    engine, repo, router = await _make_engine(tmp_path)
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        ctx = RequestContext(tenant_id="local", user_id="owner", roles=["owner", "admin"])
        hdr = {"X-Tenant-Id": "local", "X-User-Id": "owner", "X-Roles": "owner,admin"}

        # Retain an L0 source and flush -> L1 fact created
        ret = await engine.retain(
            ctx,
            "personal:owner",
            RetainRequest(
                content="Alice chose Rust for the payment settlement engine.",
                visibility=Visibility.PRIVATE,
            ),
        )
        flushed = await engine.flush_buffer(ctx, "personal:owner")
        assert flushed >= 1
        l1_mems = await repo.list_active_memories_by_source(ctx, "personal:owner", ret.source_id)
        assert len(l1_mems) == 1
        parent_l1 = l1_mems[0]

        # Persist a derived L2_observation referencing parent_l1 as its sole parent
        obs_vec = (await router.embed(["Observation: Alice uses Rust for settlement."]))[0]
        obs = MemoryItem(
            id="mem_obs_cascade_1",
            tenant_id="local",
            space_id="personal:owner",
            user_id="owner",
            agent_id="default",
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/owner/observations/obs_1.md",
            layer=MemoryLayer.L2_OBSERVATION,
            fact_type=FactType.EXPERIENCE,
            text="Observation: Alice uses Rust for settlement.",
            summary_l0="Alice uses Rust for settlement.",
            content_hash="obs_hash_cascade_1",
            attrs={"parent_memory_ids": [parent_l1.id]},
            status=MemoryStatus.ACTIVE,
            source_ids=[ret.source_id],
        )
        await repo.upsert_memory(ctx, obs, obs_vec)

        # Register connector + cursor pointing to ret.source_id, then trigger :tombstone
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            r_conn = await client.post(
                "/v1/spaces/personal:owner/connectors",
                headers=hdr,
                json={"kind": "watch", "name": "cascade-test", "visibility": "private"},
            )
            assert r_conn.status_code == 200
            conn_id = r_conn.json()["id"]

            await engine.upsert_cursor(
                ctx,
                conn_id,
                SyncCursorUpsertRequest(
                    external_id="notes/rust.md",
                    content_sha256="a" * 64,
                    source_id=ret.source_id,
                ),
            )

            r_tomb = await client.post(
                f"/v1/connectors/{conn_id}:tombstone",
                headers=hdr,
                json={"external_ids": ["notes/rust.md"], "reason": "file_deleted"},
            )
            assert r_tomb.status_code == 200, r_tomb.text
            body = r_tomb.json()
            assert body["tombstoned_cursors"] == 1
            assert body["invalidated_memories"] == 1
            assert body["retracted_observations"] == 1

            # Both L1 parent and derived L2 observation are now invalidated (not active!)
            parent_after = await repo.get_memory(ctx, parent_l1.id)
            obs_after = await repo.get_memory(ctx, obs.id)
            assert parent_after is not None and parent_after.status == MemoryStatus.INVALIDATED
            assert obs_after is not None and obs_after.status == MemoryStatus.INVALIDATED
    finally:
        app.dependency_overrides.clear()
        await engine.stop()
        await engine.aclose()
        await repo.close()


async def test_git_ingest_connector_e2e_against_live_asgi_app(tmp_path: Path) -> None:
    """Real GitIngestConnector incrementally ingests commits/files & tombstones deletions."""
    repo_dir = tmp_path / "sample_repo"
    repo_dir.mkdir()

    def _git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    _git("init")
    _git("config", "user.name", "Alice")
    _git("config", "user.email", "alice@example.com")
    (repo_dir / "README.md").write_text("# Sample Repo\n\nInitial docs.\n", encoding="utf-8")
    _git("add", "README.md")
    _git("commit", "-m", "feat: add README")

    engine, db_repo, _ = await _make_engine(tmp_path / "db")
    app.dependency_overrides[get_engine] = lambda: engine
    client = MemoHubConnectorClient(
        ConnectorConnectionConfig(base_url="http://testserver"),
        transport=ASGITransport(app=app),
    )
    connector = GitIngestConnector(
        client,
        GitIngestConfig(
            repo_dir=repo_dir,
            space_id="personal:owner",
            connector_name="sample-git",
            max_commits=20,
            include_files=True,
        ),
    )
    try:
        r1 = await connector.sync_once()
        assert r1.ingested_commits == 1
        assert r1.ingested_files == 1
        assert r1.tombstoned_files == 0
        assert r1.errors == []

        # Second commit deletes README.md and adds design.md
        (repo_dir / "README.md").unlink()
        (repo_dir / "design.md").write_text(
            "# Design\n\nEvent-driven architecture.\n", encoding="utf-8"
        )
        _git("add", "-A")
        _git("commit", "-m", "refactor: replace README with design.md")

        r2 = await connector.sync_once()
        assert r2.ingested_commits == 1
        assert r2.skipped_commits == 1
        assert r2.ingested_files == 1
        assert r2.tombstoned_files == 1
        assert r2.errors == []
    finally:
        await client.aclose()
        app.dependency_overrides.clear()
        await engine.stop()
        await engine.aclose()
        await db_repo.close()


async def test_cloudevents_10_hmac_writeguard_and_same_bucket_causal_graph(
    tmp_path: Path,
) -> None:
    """CloudEvents 1.0 verifies HMAC, redacts PII, creates CAUSAL edges, and isolates buckets."""
    secret = "ce-webhook-secret-v12"
    engine, repo, _ = await _make_engine(tmp_path, webhook_signing_secret=secret)
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        alice_hdr = {"X-Tenant-Id": "acme", "X-User-Id": "alice", "X-Roles": "owner,admin"}
        bob_hdr = {"X-Tenant-Id": "acme", "X-User-Id": "bob", "X-Roles": "member"}
        t0 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(minutes=5)
        t2 = t0 + timedelta(minutes=10)

        async def _post_ce(
            client: AsyncClient,
            payload: dict,
            headers: dict[str, str],
            *,
            bad_sig: bool = False,
        ):
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            sig = "sha256=" + ("0" * 64) if bad_sig else _sign_body(raw, secret)
            req_hdrs = {
                **headers,
                "Content-Type": "application/cloudevents+json",
                "X-MemoHub-Signature-256": sig,
            }
            return await client.post("/v1/spaces/team:ops/events", headers=req_hdrs, content=raw)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            ev1 = {
                "specversion": "1.0",
                "id": "ce-001",
                "source": "urn:deploy:ci",
                "type": "com.acme.deploy.started",
                "subject": "alice",
                "time": t0.isoformat(),
                "correlationid": "inc-42",
                "visibility": "team",
                "data": {
                    "summary": "Deploy v1.2 started (secret sk-1234567890abcdef1234567890abcdef)",
                    "slot_updates": {"deploy.status": "started"},
                },
            }
            # Bad HMAC signature -> 401
            r_bad = await _post_ce(client, ev1, alice_hdr, bad_sig=True)
            assert r_bad.status_code == 401

            # Valid CloudEvent #1 -> 200, PII redacted, L1 event anchored
            r1 = await _post_ce(client, ev1, alice_hdr)
            assert r1.status_code == 200, r1.text
            b1 = r1.json()
            assert b1["cloudevent_id"] == "ce-001"
            assert b1["pii_redacted"] is True
            assert b1["event_memory_id"] is not None
            assert b1["causal_links_created"] == 0
            ev1_mem_id = b1["event_memory_id"]

            # Duplicate CloudEvent #1 -> idempotent deduplicated=True
            r1_dup = await _post_ce(client, ev1, alice_hdr)
            assert r1_dup.status_code == 200
            assert r1_dup.json()["deduplicated"] is True

            # Sequential CloudEvent #2 -> automatic chronological CAUSAL edge ev1 -> ev2
            ev2 = {
                "specversion": "1.0",
                "id": "ce-002",
                "source": "urn:deploy:ci",
                "type": "com.acme.alert.fired",
                "subject": "alice",
                "time": t1.isoformat(),
                "correlationid": "inc-42",
                "visibility": "team",
                "data": {"summary": "Latency spike detected on gateway"},
            }
            r2 = await _post_ce(client, ev2, alice_hdr)
            assert r2.status_code == 200, r2.text
            b2 = r2.json()
            assert b2["causal_links_created"] == 1
            ev2_mem_id = b2["event_memory_id"]

            # Explicit causationid CloudEvent #3 -> links ev1 -> ev3 AND chronological ev2 -> ev3
            ev3 = {
                "specversion": "1.0",
                "id": "ce-003",
                "source": "urn:deploy:ci",
                "type": "com.acme.deploy.rolled_back",
                "subject": "alice",
                "time": t2.isoformat(),
                "causationid": "ce-001",
                "correlationid": "inc-42",
                "visibility": "team",
                "data": {"summary": "Automatic rollback completed"},
            }
            r3 = await _post_ce(client, ev3, alice_hdr)
            assert r3.status_code == 200, r3.text
            b3 = r3.json()
            assert b3["causal_links_created"] == 2
            ev3_mem_id = b3["event_memory_id"]

            # Bob sends a PRIVATE CloudEvent with same correlationid -> MUST NOT link to TEAM!
            alice_ctx = RequestContext(tenant_id="acme", user_id="alice", roles=["owner", "admin"])
            await engine.grant_acl(
                alice_ctx,
                "team:ops",
                AclGrantRequest(
                    principal_id="bob",
                    permission=AclPermission.WRITE,
                    resource_uri_prefix="mem://",
                ),
            )
            ev_bob = {
                "specversion": "1.0",
                "id": "ce-bob-1",
                "source": "urn:bob:local",
                "type": "com.acme.note",
                "subject": "bob",
                "time": (t2 + timedelta(minutes=1)).isoformat(),
                "correlationid": "inc-42",
                "visibility": "private",
                "data": {"summary": "Bob private investigation note"},
            }
            r_bob = await _post_ce(client, ev_bob, bob_hdr)
            assert r_bob.status_code == 200, r_bob.text
            assert r_bob.json()["causal_links_created"] == 0

            # Verify causal edges via GET /v1/spaces/team:ops/graph
            r_graph = await client.get("/v1/spaces/team:ops/graph", headers=alice_hdr)
            assert r_graph.status_code == 200, r_graph.text
            links = r_graph.json()["links"]
            causal_edges = {
                (lnk["from_memory_id"], lnk["to_memory_id"])
                for lnk in links
                if lnk["link_type"] == LinkType.CAUSAL.value
            }
            assert (ev1_mem_id, ev2_mem_id) in causal_edges
            assert (ev1_mem_id, ev3_mem_id) in causal_edges
            assert (ev2_mem_id, ev3_mem_id) in causal_edges
    finally:
        app.dependency_overrides.clear()
        await engine.stop()
        await engine.aclose()
        await repo.close()


def test_cli_parser_supports_watch_and_ingest_git_subcommands() -> None:
    """CLI exposes thin-shell `watch` and `ingest-git` subcommands cleanly."""
    parser = build_parser()
    w_args = parser.parse_args(["watch", "./docs", "--space", "team:eng", "--once", "--json"])
    assert w_args.command == "watch"
    assert w_args.directory == "./docs"
    assert w_args.space == "team:eng"
    assert w_args.once is True
    assert w_args.as_json is True

    g_args = parser.parse_args(
        ["ingest-git", ".", "--space", "team:eng", "--max-commits", "25", "--no-include-files"]
    )
    assert g_args.command == "ingest-git"
    assert g_args.repo_path == "."
    assert g_args.max_commits == 25
    assert g_args.include_files is False


async def test_audit_regressions_idor_team_guard_secrets_edit_cleanup_and_ce_acl(
    tmp_path: Path,
) -> None:
    """Regressions for M2 P0/P1/P2 audit findings: IDOR, TEAM guard, secrets, edits, CE ACL."""
    engine, repo, _ = await _make_engine(tmp_path / "db")
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        alice_hdr = {"X-Tenant-Id": "t1", "X-User-Id": "alice", "X-Roles": "owner,admin"}
        bob_hdr = {"X-Tenant-Id": "t1", "X-User-Id": "bob", "X-Roles": "member"}
        alice_ctx = RequestContext(tenant_id="t1", user_id="alice", roles=["owner", "admin"])

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # P1 #5: *_ref plaintext and *_token keys rejected; valid env ref + max_tokens ok
            for bad_cfg in (
                {"api_key_ref": "sk-plaintext-raw-secret"},
                {"github_token": "ghp_rawtoken12345"},
                {"aws_access_key": "AKIA1234567890"},
            ):
                r_bad = await client.post(
                    "/v1/spaces/team:eng/connectors",
                    headers=alice_hdr,
                    json={"kind": "github", "name": "bad", "config": bad_cfg},
                )
                assert r_bad.status_code == 422

            r_good = await client.post(
                "/v1/spaces/team:eng/connectors",
                headers=alice_hdr,
                json={
                    "kind": "github",
                    "name": "good-team",
                    "visibility": "team",
                    "config": {"api_key_ref": "env:GH_TOKEN", "max_tokens": 2048},
                },
            )
            assert r_good.status_code == 200, r_good.text
            team_conn_id = r_good.json()["id"]

            # P2 #7: Member cannot auto-create a new team:* space via TEAM connector (403, no space)
            r_no_space = await client.post(
                "/v1/spaces/team:brandnew/connectors",
                headers=bob_hdr,
                json={"kind": "watch", "name": "steal", "visibility": "team"},
            )
            assert r_no_space.status_code == 403
            assert await repo.get_space(alice_ctx, "team:brandnew") is None

            # P0 #2: Bob with space WRITE ACL cannot upsert cursor, tombstone, or delete TEAM conn
            await engine.grant_acl(
                alice_ctx,
                "team:eng",
                AclGrantRequest(
                    principal_id="bob",
                    permission=AclPermission.WRITE,
                    resource_uri_prefix="mem://",
                ),
            )
            r_bob_cur = await client.put(
                f"/v1/connectors/{team_conn_id}/cursors",
                headers=bob_hdr,
                json={"external_id": "poison", "content_sha256": "a" * 64},
            )
            assert r_bob_cur.status_code == 403
            r_bob_tomb = await client.post(
                f"/v1/connectors/{team_conn_id}:tombstone",
                headers=bob_hdr,
                json={"external_ids": ["poison"]},
            )
            assert r_bob_tomb.status_code == 403
            r_bob_del = await client.delete(
                f"/v1/connectors/{team_conn_id}", headers=bob_hdr
            )
            assert r_bob_del.status_code == 403

            # P0 #1: Poisoning TEAM connector cursor with Alice's PRIVATE resource is rejected (403)
            priv_res = await engine.retain(
                alice_ctx,
                "personal:alice",
                RetainRequest(
                    content="# Alice Personal Diary\nSecret personal notes.",
                    visibility=Visibility.PRIVATE,
                    task_type="rag_only",
                ),
            )
            r_cross_space = await client.put(
                f"/v1/connectors/{team_conn_id}/cursors",
                headers=alice_hdr,
                json={
                    "external_id": "cross-space",
                    "resource_id": priv_res.resource_id,
                    "content_sha256": "b" * 64,
                },
            )
            assert r_cross_space.status_code == 403

            # Same space but PRIVATE resource into TEAM connector -> also rejected (403)
            team_priv_res = await engine.retain(
                alice_ctx,
                "team:eng",
                RetainRequest(
                    content="# Alice Private In Team Space\nDo not delete via team connector.",
                    visibility=Visibility.PRIVATE,
                    task_type="rag_only",
                ),
            )
            r_cross_vis = await client.put(
                f"/v1/connectors/{team_conn_id}/cursors",
                headers=alice_hdr,
                json={
                    "external_id": "cross-vis",
                    "resource_id": team_priv_res.resource_id,
                    "content_sha256": "c" * 64,
                },
            )
            assert r_cross_vis.status_code == 403

            # P2 #9: PUT /cursors on missing connector returns 404 (not 422)
            r_404 = await client.put(
                "/v1/connectors/conn_does_not_exist/cursors",
                headers=alice_hdr,
                json={"external_id": "x"},
            )
            assert r_404.status_code == 404

            # P1 #6: File edit cleans up superseded RAG resource (zero old version residue)
            watch_dir = tmp_path / "edit_dir"
            watch_dir.mkdir()
            doc = watch_dir / "note.md"
            doc.write_text("# Note\n\nOLD_TOKEN_ALPHA_111\n", encoding="utf-8")
            conn_client = MemoHubConnectorClient(
                ConnectorConnectionConfig(
                    base_url="http://testserver",
                    tenant_id="t1",
                    user_id="alice",
                    roles=("owner", "admin"),
                ),
                transport=ASGITransport(app=app),
            )
            watcher = DirectoryWatchConnector(
                conn_client,
                WatchConfig(
                    root_dir=watch_dir,
                    space_id="personal:alice",
                    connector_name="edit-watch",
                    visibility=Visibility.PRIVATE,
                ),
            )
            try:
                await watcher.sync_once()
                doc.write_text("# Note\n\nNEW_TOKEN_BETA_222\n", encoding="utf-8")
                await watcher.sync_once()
                rec_old = await engine.recall(
                    alice_ctx,
                    "personal:alice",
                    RecallRequest(query="OLD_TOKEN_ALPHA_111", search_mode="hybrid"),
                )
                assert not any("OLD_TOKEN_ALPHA_111" in c.text for c in rec_old.resource_chunks)
                rec_new = await engine.recall(
                    alice_ctx,
                    "personal:alice",
                    RecallRequest(query="NEW_TOKEN_BETA_222", search_mode="hybrid"),
                )
                assert any("NEW_TOKEN_BETA_222" in c.text for c in rec_new.resource_chunks)
            finally:
                await conn_client.aclose()

            # P1 #3: CloudEvents InvalidInputError does NOT echo raw unredacted body in 422
            raw_secret = "sk-rawsecret1234567890abcdef1234567890"
            r_ce_err = await client.post(
                "/v1/spaces/team:eng/events",
                headers={**alice_hdr, "Content-Type": "application/cloudevents+json"},
                json={
                    "specversion": "1.0",
                    "id": "   ",
                    "source": "urn:test",
                    "type": "com.acme.bad",
                    "data": {"leak": raw_secret},
                },
            )
            assert r_ce_err.status_code == 422
            assert raw_secret not in r_ce_err.text

            # P1 #4: Restricted CloudEvent enforces URI write ACL & redacts attrs PII
            carol_hdr = {"X-Tenant-Id": "t1", "X-User-Id": "carol", "X-Roles": "member"}
            await engine.grant_acl(
                alice_ctx,
                "team:eng",
                AclGrantRequest(
                    principal_id="carol",
                    permission=AclPermission.WRITE,
                    resource_uri_prefix="mem://team/eng/slots/",
                ),
            )
            await engine.grant_acl(
                alice_ctx,
                "team:eng",
                AclGrantRequest(
                    principal_id="carol",
                    permission=AclPermission.WRITE,
                    resource_uri_prefix="mem://team/eng/events/allowed/",
                ),
            )
            r_ce_rest = await client.post(
                "/v1/spaces/team:eng/events",
                headers={**carol_hdr, "Content-Type": "application/cloudevents+json"},
                json={
                    "specversion": "1.0",
                    "id": "ce-unauth",
                    "source": "urn:carol",
                    "type": "com.acme.restricted",
                    "visibility": "restricted",
                    "data": {"uri_subpath": "secret/hr", "summary": "Should be denied"},
                },
            )
            assert r_ce_rest.status_code == 403
            r_ce_allowed = await client.post(
                "/v1/spaces/team:eng/events",
                headers={**carol_hdr, "Content-Type": "application/cloudevents+json"},
                json={
                    "specversion": "1.0",
                    "id": "ce-auth-ok",
                    "source": "urn:carol",
                    "type": "com.acme.restricted",
                    "visibility": "restricted",
                    "data": {"uri_subpath": "events/allowed", "summary": "Allowed prefix"},
                },
            )
            assert r_ce_allowed.status_code == 200, r_ce_allowed.text

            r_ce_pii = await client.post(
                "/v1/spaces/team:eng/events",
                headers={**alice_hdr, "Content-Type": "application/cloudevents+json"},
                json={
                    "specversion": "1.0",
                    "id": "ce-pii-1",
                    "source": f"urn:key:{raw_secret}",
                    "type": "com.acme.pii",
                    "visibility": "team",
                    "data": {"summary": "Check attrs redaction"},
                },
            )
            assert r_ce_pii.status_code == 200, r_ce_pii.text
            ev_mem = await repo.get_memory(alice_ctx, r_ce_pii.json()["event_memory_id"])
            assert ev_mem is not None
            assert raw_secret not in json.dumps(ev_mem.attrs, ensure_ascii=False)
    finally:
        app.dependency_overrides.clear()
        await engine.stop()
        await engine.aclose()
        await repo.close()

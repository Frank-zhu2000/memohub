"""v1.2-M1 TDD suite: multimodal attachment storage, 4-tier SQL ACL, quota & 23-table PG RLS."""

from __future__ import annotations

import inspect
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from memohub.exceptions import ConflictError
from memohub.models import (
    AclEntry,
    AclPermission,
    AttachmentModality,
    AttachmentParseStatus,
    AttachmentRecord,
    RequestContext,
    SpaceKind,
    SpaceRecord,
    SubjectKeyRecord,
    Visibility,
    compute_subject_key_hash,
)
from memohub.storage.base import StorageRepository
from memohub.storage.postgres_repo import PostgresRepository, render_postgres_migration_sql
from memohub.storage.sqlite_repo import SqliteRepository


class _PgFakeCursor:
    def __init__(self, pool: _PgFakePool) -> None:
        self._pool = pool

    async def execute(self, sql: str, params: Any = None) -> _PgFakeCursor:
        self._pool.executed.append((sql, params))
        if self._pool.on_execute is not None:
            self._pool.on_execute(sql, params)
        return self

    async def fetchone(self) -> dict[str, Any] | None:
        if self._pool.fetchone_queue:
            return self._pool.fetchone_queue.pop(0)
        return None

    async def fetchall(self) -> list[dict[str, Any]]:
        if self._pool.fetchall_queue:
            return self._pool.fetchall_queue.pop(0)
        return []

    @property
    def rowcount(self) -> int:
        return self._pool.next_rowcount


class _PgFakeConn:
    def __init__(self, pool: _PgFakePool) -> None:
        self._pool = pool

    @asynccontextmanager
    async def transaction(self):
        yield self

    @asynccontextmanager
    async def cursor(self, **_kwargs: Any):
        yield _PgFakeCursor(self._pool)


class _PgFakePool:
    def __init__(self) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.fetchone_queue: list[dict[str, Any] | None] = []
        self.fetchall_queue: list[list[dict[str, Any]]] = []
        self.next_rowcount: int = 1
        self.on_execute: Any = None

    @asynccontextmanager
    async def connection(self):
        yield _PgFakeConn(self)


def _assert_pg_placeholders_balanced(pool: _PgFakePool) -> None:
    for sql, params in pool.executed:
        expected = sql.count("%s")
        actual = 0 if params is None else len(params)
        assert expected == actual, f"Placeholder mismatch ({expected} != {actual}) in:\n{sql}"


def _make_attachment(
    *,
    att_id: str,
    tenant_id: str = "t1",
    space_id: str = "team:eng",
    subject_id: str = "alice",
    agent_id: str = "agent_a",
    visibility: Visibility = Visibility.PRIVATE,
    uri_path: str | None = None,
    filename: str = "架构图.png",
    media_type: str = "image/png",
    modality: AttachmentModality = AttachmentModality.IMAGE,
    byte_size: int = 2048,
    sha256: str = "a" * 64,
    storage_backend: str = "local",
    blob_uri: str = "attachments/t1/hash/att.bin",
    encrypted: bool = False,
    kek_id: str | None = None,
    subject_key_hash: str | None = None,
    parse_status: AttachmentParseStatus = AttachmentParseStatus.PENDING,
    tags: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    created_at: datetime | None = None,
) -> AttachmentRecord:
    ts = created_at or datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    return AttachmentRecord(
        id=att_id,
        tenant_id=tenant_id,
        space_id=space_id,
        subject_id=subject_id,
        agent_id=agent_id,
        visibility=visibility,
        uri_path=uri_path or f"mem://team/eng/attachments/{att_id}",
        filename=filename,
        media_type=media_type,
        modality=modality,
        byte_size=byte_size,
        sha256=sha256,
        storage_backend="s3" if storage_backend == "s3" else "local",
        blob_uri=blob_uri,
        encrypted=encrypted,
        kek_id=kek_id,
        subject_key_hash=subject_key_hash,
        parse_status=parse_status,
        tags=list(tags or []),
        metadata=dict(metadata or {}),
        created_at=ts,
        updated_at=ts,
    )


def _attachment_to_pg_row(att: AttachmentRecord) -> dict[str, Any]:
    return {
        "id": att.id,
        "tenant_id": att.tenant_id,
        "space_id": att.space_id,
        "subject_id": att.subject_id,
        "agent_id": att.agent_id,
        "visibility": att.visibility.value,
        "uri_path": att.uri_path,
        "filename": att.filename,
        "media_type": att.media_type,
        "modality": att.modality.value,
        "byte_size": att.byte_size,
        "sha256": att.sha256,
        "storage_backend": att.storage_backend,
        "blob_uri": att.blob_uri,
        "encrypted": att.encrypted,
        "kek_id": att.kek_id,
        "subject_key_hash": att.subject_key_hash,
        "ingest_mode": att.ingest_mode,
        "parse_mode": att.parse_mode,
        "parse_status": att.parse_status.value,
        "parser_provider": att.parser_provider,
        "extracted_text": att.extracted_text,
        "summary_l0": att.summary_l0,
        "pii_redacted": att.pii_redacted,
        "matched_guard_rules_json": list(att.matched_guard_rules),
        "parse_error": att.parse_error,
        "resource_id": att.resource_id,
        "source_id": att.source_id,
        "tags_json": list(att.tags),
        "metadata_json": dict(att.metadata),
        "status": att.status,
        "created_at": att.created_at,
        "updated_at": att.updated_at,
        "deleted_at": att.deleted_at,
    }


def test_storage_repository_attachment_contract_and_23_pg_force_rls_tables() -> None:
    """Verify 93 abstract StorageRepository methods & 23 FORCE RLS tables in PG DDL."""
    abstracts = StorageRepository.__abstractmethods__
    assert len(abstracts) == 102

    expected_attachment_methods = (
        "insert_attachment",
        "get_attachment",
        "get_attachment_by_sha256",
        "can_write_attachment",
        "list_attachments",
        "update_attachment_parse_state",
        "soft_delete_attachment",
        "list_subject_attachments_for_erasure",
    )
    for name in expected_attachment_methods:
        assert name in abstracts, f"Missing abstract method {name}"
        base_fn = getattr(StorageRepository, name)
        assert inspect.iscoroutinefunction(base_fn)
        assert getattr(SqliteRepository, name) is not base_fn
        assert getattr(PostgresRepository, name) is not base_fn

    sig_list = inspect.signature(StorageRepository.list_attachments)
    assert list(sig_list.parameters) == [
        "self",
        "ctx",
        "space_id",
        "modality",
        "parse_status",
        "limit",
        "offset",
    ]
    assert sig_list.parameters["modality"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig_list.parameters["limit"].default == 50
    assert sig_list.parameters["offset"].default == 0

    sig_upd = inspect.signature(StorageRepository.update_attachment_parse_state)
    assert list(sig_upd.parameters) == [
        "self",
        "ctx",
        "attachment_id",
        "parse_status",
        "parser_provider",
        "extracted_text",
        "summary_l0",
        "pii_redacted",
        "matched_guard_rules",
        "parse_error",
        "resource_id",
        "source_id",
        "metadata",
        "ingest_mode",
        "clear_resource_id",
        "blob_uri",
    ]
    assert sig_upd.parameters["parse_status"].kind is inspect.Parameter.KEYWORD_ONLY

    assert len(PostgresRepository._TENANT_TABLES) == 25
    assert "memory_attachments" in PostgresRepository._TENANT_TABLES
    ddl = render_postgres_migration_sql(1024)
    assert "CREATE TABLE IF NOT EXISTS memory_attachments" in ddl
    assert "ALTER TABLE memory_attachments ENABLE ROW LEVEL SECURITY" in ddl
    assert "ALTER TABLE memory_attachments FORCE ROW LEVEL SECURITY" in ddl
    assert "CREATE POLICY memory_attachments_tenant_isolation ON memory_attachments" in ddl


async def test_sqlite_attachment_crud_dedup_parse_state_and_reopen(tmp_path: Path) -> None:
    """Verify full UTF-8 attachment CRUD, sha256 dedup, parse transitions, and disk persistence."""
    db_file = tmp_path / "附件目录_中文" / "memohub.db"
    repo = SqliteRepository(str(db_file), embedding_dim=16)
    await repo.init_schema()
    try:
        alice = RequestContext(
            tenant_id="t_crud", user_id="alice", agent_id="agent_a", roles=["member"]
        )
        other_tenant = RequestContext(
            tenant_id="t_other", user_id="alice", agent_id="agent_a", roles=["admin"]
        )
        await repo.ensure_space(
            alice,
            SpaceRecord(
                id="personal:alice",
                tenant_id="t_crud",
                kind=SpaceKind.PERSONAL,
                owner_id="alice",
            ),
        )

        t0 = datetime(2026, 12, 6, 8, 0, tzinfo=UTC)
        t1 = t0 + timedelta(minutes=5)
        att_img = _make_attachment(
            att_id="att_img_1",
            tenant_id="t_crud",
            space_id="personal:alice",
            subject_id="alice",
            agent_id="agent_a",
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/alice/attachments/att_img_1",
            filename="系统架构_v12.png",
            media_type="image/png",
            modality=AttachmentModality.IMAGE,
            byte_size=4096,
            sha256="1" * 64,
            storage_backend="local",
            blob_uri="t_crud/subhash/att_img_1.enc",
            encrypted=True,
            kek_id="master-v1",
            subject_key_hash=compute_subject_key_hash("t_crud", "alice"),
            parse_status=AttachmentParseStatus.PENDING,
            tags=["架构", "v12"],
            metadata={"width": 1920, "height": 1080},
            created_at=t0,
        )
        att_pdf = _make_attachment(
            att_id="att_pdf_1",
            tenant_id="t_crud",
            space_id="personal:alice",
            subject_id="alice",
            agent_id="agent_a",
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/alice/attachments/att_pdf_1",
            filename="设计说明书.pdf",
            media_type="application/pdf",
            modality=AttachmentModality.DOCUMENT,
            byte_size=12000,
            sha256="2" * 64,
            parse_status=AttachmentParseStatus.PENDING,
            tags=["spec"],
            created_at=t1,
        )
        inserted_img = await repo.insert_attachment(alice, att_img)
        inserted_pdf = await repo.insert_attachment(alice, att_pdf)
        assert inserted_img.filename == "系统架构_v12.png"
        assert inserted_img.encrypted is True
        assert inserted_img.kek_id == "master-v1"
        assert inserted_img.tags == ["架构", "v12"]
        assert inserted_img.metadata == {"width": 1920, "height": 1080}
        assert inserted_pdf.modality == AttachmentModality.DOCUMENT

        # Duplicate ID in same tenant -> ConflictError; cross-tenant overwrite -> PermissionError
        with pytest.raises(ConflictError):
            await repo.insert_attachment(alice, att_img)
        with pytest.raises(PermissionError):
            await repo.insert_attachment(other_tenant, att_img)
        with pytest.raises(PermissionError):
            await repo.insert_attachment(
                other_tenant, att_img.model_copy(update={"tenant_id": "t_other"})
            )

        # Dedup lookup by sha256 (empty sha returns None; wrong space/subject/tenant returns None)
        assert await repo.get_attachment_by_sha256(alice, "personal:alice", "alice", "") is None
        hit = await repo.get_attachment_by_sha256(alice, "personal:alice", "alice", "1" * 64)
        assert hit is not None and hit.id == "att_img_1"
        assert await repo.get_attachment_by_sha256(alice, "other_space", "alice", "1" * 64) is None
        assert await repo.get_attachment_by_sha256(alice, "personal:alice", "bob", "1" * 64) is None
        assert (
            await repo.get_attachment_by_sha256(other_tenant, "personal:alice", "alice", "1" * 64)
            is None
        )

        # Parse lifecycle: PENDING -> PROCESSING -> FAILED -> DONE (clears stale error)
        p1 = await repo.update_attachment_parse_state(
            alice, "att_img_1", parse_status=AttachmentParseStatus.PROCESSING
        )
        assert p1 is not None and p1.parse_status == AttachmentParseStatus.PROCESSING
        assert p1.parse_error is None

        p2 = await repo.update_attachment_parse_state(
            alice,
            "att_img_1",
            parse_status=AttachmentParseStatus.FAILED,
            parse_error="upstream VLM timeout",
        )
        assert p2 is not None
        assert p2.parse_status == AttachmentParseStatus.FAILED
        assert p2.parse_error == "upstream VLM timeout"
        assert p2.metadata == {"width": 1920, "height": 1080}

        p3 = await repo.update_attachment_parse_state(
            alice,
            "att_img_1",
            parse_status=AttachmentParseStatus.DONE,
            parser_provider="vlm:qwen-vl-max",
            extracted_text="图中展示了 MemoHub 存储层与 [REDACTED_PHONE]",
            summary_l0="MemoHub 架构图",
            pii_redacted=True,
            matched_guard_rules=["cn_phone"],
            resource_id="res_att_1",
            source_id="src_att_1",
            metadata={"width": 1920, "height": 1080, "tokens": 350},
        )
        assert p3 is not None
        assert p3.parse_status == AttachmentParseStatus.DONE
        assert p3.parse_error is None
        assert p3.parser_provider == "vlm:qwen-vl-max"
        assert p3.pii_redacted is True
        assert p3.matched_guard_rules == ["cn_phone"]
        assert p3.resource_id == "res_att_1"
        assert p3.source_id == "src_att_1"
        assert p3.metadata == {"width": 1920, "height": 1080, "tokens": 350}

        # List filtering & pagination (ordered by created_at DESC, id DESC)
        all_items, total = await repo.list_attachments(alice, "personal:alice", limit=1, offset=0)
        assert total == 2 and [a.id for a in all_items] == ["att_pdf_1"]
        page2, total2 = await repo.list_attachments(alice, "personal:alice", limit=1, offset=1)
        assert total2 == 2 and [a.id for a in page2] == ["att_img_1"]
        assert await repo.list_attachments(alice, "personal:alice", limit=0) == ([], 0)

        done_imgs, done_total = await repo.list_attachments(
            alice,
            "personal:alice",
            modality=AttachmentModality.IMAGE,
            parse_status=AttachmentParseStatus.DONE,
        )
        assert done_total == 1 and [a.id for a in done_imgs] == ["att_img_1"]
    finally:
        await repo.close()

    # Reopen from disk to confirm persistence & soft-delete semantics
    repo2 = SqliteRepository(str(db_file), embedding_dim=16)
    await repo2.init_schema()
    try:
        alice = RequestContext(
            tenant_id="t_crud", user_id="alice", agent_id="agent_a", roles=["member"]
        )
        reopened = await repo2.get_attachment(alice, "att_img_1")
        assert reopened is not None
        assert reopened.filename == "系统架构_v12.png"
        assert reopened.parse_status == AttachmentParseStatus.DONE
        assert reopened.matched_guard_rules == ["cn_phone"]

        assert await repo2.soft_delete_attachment(alice, "att_img_1") is True
        assert await repo2.soft_delete_attachment(alice, "att_img_1") is False
        assert await repo2.get_attachment(alice, "att_img_1") is None
        assert (
            await repo2.get_attachment_by_sha256(alice, "personal:alice", "alice", "1" * 64)
            is None
        )
        assert (
            await repo2.update_attachment_parse_state(
                alice, "att_img_1", parse_status=AttachmentParseStatus.DONE
            )
            is None
        )
        remaining, rem_total = await repo2.list_attachments(alice, "personal:alice")
        assert rem_total == 1 and [a.id for a in remaining] == ["att_pdf_1"]
    finally:
        await repo2.close()


async def test_sqlite_attachment_four_tier_acl_and_cross_tenant_zero_leaks(
    tmp_path: Path,
) -> None:
    """Verify strict SQL 4-tier ACL pushdown (private/agent/team/restricted) & cross-tenant = 0."""
    repo = SqliteRepository(str(tmp_path / "acl.db"), embedding_dim=16)
    await repo.init_schema()
    try:
        admin = RequestContext(tenant_id="t1", user_id="boss", agent_id="ag_boss", roles=["admin"])
        owner = RequestContext(tenant_id="t1", user_id="lead", agent_id="ag_lead", roles=["member"])
        alice_a = RequestContext(
            tenant_id="t1", user_id="alice", agent_id="ag_alpha", roles=["member"]
        )
        alice_b = RequestContext(
            tenant_id="t1", user_id="alice", agent_id="ag_beta", roles=["member"]
        )
        bob_ro = RequestContext(
            tenant_id="t1", user_id="bob", agent_id="ag_bob", roles=["member"]
        )
        carol_rw = RequestContext(
            tenant_id="t1", user_id="carol", agent_id="ag_carol", roles=["member"]
        )
        outsider = RequestContext(
            tenant_id="t1", user_id="eve", agent_id="ag_eve", roles=["member"]
        )
        other_tenant_admin = RequestContext(
            tenant_id="t2", user_id="boss", agent_id="ag_boss", roles=["admin"]
        )

        await repo.ensure_space(
            owner,
            SpaceRecord(id="team:sec", tenant_id="t1", kind=SpaceKind.TEAM, owner_id="lead"),
        )
        await repo.grant_acl(
            owner,
            AclEntry(
                id="acl_alice_w",
                tenant_id="t1",
                space_id="team:sec",
                resource_uri_prefix="mem://team/sec/inc_1/",
                principal_id="alice",
                permission=AclPermission.WRITE,
            ),
        )
        await repo.grant_acl(
            owner,
            AclEntry(
                id="acl_bob_r",
                tenant_id="t1",
                space_id="team:sec",
                resource_uri_prefix="mem://team/sec/inc_1/",
                principal_id="bob",
                permission=AclPermission.READ,
            ),
        )
        await repo.grant_acl(
            owner,
            AclEntry(
                id="acl_carol_w",
                tenant_id="t1",
                space_id="team:sec",
                resource_uri_prefix="mem://team/sec/",
                principal_id="carol",
                permission=AclPermission.WRITE,
            ),
        )

        # Insert 5 attachments covering all 4 visibility tiers + LIKE-wildcard trap URI
        att_priv = _make_attachment(
            att_id="att_priv",
            space_id="team:sec",
            subject_id="alice",
            agent_id="ag_alpha",
            visibility=Visibility.PRIVATE,
            uri_path="mem://private/alice/attachments/att_priv",
            sha256="p" * 64,
        )
        att_agent = _make_attachment(
            att_id="att_agent",
            space_id="team:sec",
            subject_id="alice",
            agent_id="ag_alpha",
            visibility=Visibility.AGENT,
            uri_path="mem://agent/ag_alpha/attachments/att_agent",
            sha256="g" * 64,
        )
        att_team = _make_attachment(
            att_id="att_team",
            space_id="team:sec",
            subject_id="alice",
            agent_id="ag_alpha",
            visibility=Visibility.TEAM,
            uri_path="mem://team/sec/attachments/att_team",
            sha256="m" * 64,
        )
        att_rest_ok = _make_attachment(
            att_id="att_rest_ok",
            space_id="team:sec",
            subject_id="alice",
            agent_id="ag_alpha",
            visibility=Visibility.RESTRICTED,
            uri_path="mem://team/sec/inc_1/attachments/att_rest_ok",
            sha256="r" * 64,
        )
        att_rest_trap = _make_attachment(
            att_id="att_rest_trap",
            space_id="team:sec",
            subject_id="boss",
            agent_id="ag_boss",
            visibility=Visibility.RESTRICTED,
            uri_path="mem://team/sec/incX1/attachments/att_rest_trap",
            sha256="x" * 64,
        )

        await repo.insert_attachment(alice_a, att_priv)
        await repo.insert_attachment(alice_a, att_agent)
        await repo.insert_attachment(alice_a, att_team)
        await repo.insert_attachment(alice_a, att_rest_ok)
        await repo.insert_attachment(admin, att_rest_trap)

        # Write precondition guards
        with pytest.raises(PermissionError):
            await repo.insert_attachment(
                bob_ro,
                _make_attachment(
                    att_id="att_bad_priv",
                    space_id="team:sec",
                    subject_id="alice",
                    visibility=Visibility.PRIVATE,
                ),
            )
        with pytest.raises(PermissionError):
            await repo.insert_attachment(
                alice_b,
                _make_attachment(
                    att_id="att_bad_agent",
                    space_id="team:sec",
                    subject_id="alice",
                    agent_id="ag_alpha",
                    visibility=Visibility.AGENT,
                ),
            )
        with pytest.raises(PermissionError):
            await repo.insert_attachment(
                outsider,
                _make_attachment(
                    att_id="att_bad_space",
                    space_id="team:sec",
                    subject_id="eve",
                    visibility=Visibility.TEAM,
                ),
            )
        with pytest.raises(PermissionError):
            await repo.insert_attachment(
                alice_a,
                _make_attachment(
                    att_id="att_bad_rest",
                    space_id="team:sec",
                    subject_id="alice",
                    visibility=Visibility.RESTRICTED,
                    uri_path="mem://team/sec/incX1/attachments/forbidden",
                ),
            )

        # 1. PRIVATE: only Alice (any agent of Alice) reads; even admin & owner are blocked!
        assert await repo.get_attachment(alice_a, "att_priv") is not None
        assert await repo.get_attachment(alice_b, "att_priv") is not None
        for blocked in (admin, owner, bob_ro, carol_rw, outsider, other_tenant_admin):
            assert await repo.get_attachment(blocked, "att_priv") is None
            assert (
                await repo.get_attachment_by_sha256(blocked, "team:sec", "alice", "p" * 64)
                is None
            )
        for mut_blocked in (admin, owner, bob_ro, carol_rw, outsider):
            with pytest.raises(PermissionError):
                await repo.update_attachment_parse_state(
                    mut_blocked, "att_priv", parse_status=AttachmentParseStatus.DONE
                )
            with pytest.raises(PermissionError):
                await repo.soft_delete_attachment(mut_blocked, "att_priv")

        # 2. AGENT: strictly ag_alpha; alice_b (same user, different agent) & admin cannot read!
        assert await repo.get_attachment(alice_a, "att_agent") is not None
        for blocked in (alice_b, admin, owner, bob_ro, outsider, other_tenant_admin):
            assert await repo.get_attachment(blocked, "att_agent") is None
        with pytest.raises(PermissionError):
            await repo.soft_delete_attachment(alice_b, "att_agent")

        # 3. TEAM: owner, admin, bob_ro, carol_rw, alice read; outsider & t2 admin blocked!
        for reader in (admin, owner, alice_a, bob_ro, carol_rw):
            assert await repo.get_attachment(reader, "att_team") is not None
        assert await repo.get_attachment(outsider, "att_team") is None
        assert await repo.get_attachment(other_tenant_admin, "att_team") is None
        # Read-only Bob cannot mutate/delete TEAM; write-authorized Carol can!
        with pytest.raises(PermissionError):
            await repo.update_attachment_parse_state(
                bob_ro, "att_team", parse_status=AttachmentParseStatus.DONE
            )
        with pytest.raises(PermissionError):
            await repo.soft_delete_attachment(bob_ro, "att_team")
        updated_team = await repo.update_attachment_parse_state(
            carol_rw, "att_team", parse_status=AttachmentParseStatus.DONE
        )
        assert updated_team is not None and updated_team.parse_status == AttachmentParseStatus.DONE

        # 4. RESTRICTED: literal prefix match (inc_1 != incX1); non-admin owner needs ACL!
        assert await repo.get_attachment(bob_ro, "att_rest_ok") is not None
        assert await repo.get_attachment(bob_ro, "att_rest_trap") is None
        assert await repo.get_attachment(owner, "att_rest_ok") is None
        assert await repo.get_attachment(owner, "att_rest_trap") is None
        assert await repo.get_attachment(admin, "att_rest_ok") is not None
        assert await repo.get_attachment(admin, "att_rest_trap") is not None
        with pytest.raises(PermissionError):
            await repo.soft_delete_attachment(bob_ro, "att_rest_ok")

        # 5. list_attachments returns exact authorized sets per actor
        def _ids(res: tuple[list[AttachmentRecord], int]) -> set[str]:
            items, cnt = res
            assert len(items) == cnt
            return {a.id for a in items}

        assert _ids(await repo.list_attachments(alice_a, "team:sec")) == {
            "att_priv",
            "att_agent",
            "att_team",
            "att_rest_ok",
        }
        assert _ids(await repo.list_attachments(alice_b, "team:sec")) == {
            "att_priv",
            "att_team",
            "att_rest_ok",
        }
        assert _ids(await repo.list_attachments(bob_ro, "team:sec")) == {"att_team", "att_rest_ok"}
        assert _ids(await repo.list_attachments(owner, "team:sec")) == {"att_team"}
        assert _ids(await repo.list_attachments(admin, "team:sec")) == {
            "att_team",
            "att_rest_ok",
            "att_rest_trap",
        }
        assert _ids(await repo.list_attachments(outsider, "team:sec")) == set()
        assert _ids(await repo.list_attachments(other_tenant_admin, "team:sec")) == set()

        # Cross-tenant update/delete return None/False cleanly without leaking existence
        assert (
            await repo.update_attachment_parse_state(
                other_tenant_admin, "att_team", parse_status=AttachmentParseStatus.FAILED
            )
            is None
        )
        assert await repo.soft_delete_attachment(other_tenant_admin, "att_team") is False
    finally:
        await repo.close()


async def test_sqlite_storage_bytes_accounting_and_23_table_zero_residue_erasure(
    tmp_path: Path,
) -> None:
    """Verify active attachment byte_size in storage_bytes, shared DEK safety & 0-residue."""
    repo = SqliteRepository(str(tmp_path / "erasure.db"), embedding_dim=16)
    await repo.init_schema()
    try:
        admin = RequestContext(
            tenant_id="t_er", user_id="boss", agent_id="ag_boss", roles=["admin"]
        )
        alice = RequestContext(
            tenant_id="t_er", user_id="alice", agent_id="ag_alice", roles=["member"]
        )
        bob = RequestContext(tenant_id="t_er", user_id="bob", agent_id="ag_bob", roles=["member"])
        other_tenant = RequestContext(
            tenant_id="t_other", user_id="boss", agent_id="ag_boss", roles=["admin"]
        )

        await repo.ensure_space(
            admin,
            SpaceRecord(id="team:ops", tenant_id="t_er", kind=SpaceKind.TEAM, owner_id="boss"),
        )
        await repo.ensure_space(
            alice,
            SpaceRecord(
                id="personal:alice", tenant_id="t_er", kind=SpaceKind.PERSONAL, owner_id="alice"
            ),
        )
        for uid in ("alice", "bob"):
            await repo.grant_acl(
                admin,
                AclEntry(
                    id=f"acl_ops_{uid}",
                    tenant_id="t_er",
                    space_id="team:ops",
                    resource_uri_prefix="mem://",
                    principal_id=uid,
                    permission=AclPermission.WRITE,
                ),
            )

        # Provision active per-subject DEK for Alice (no cold_archive_blobs; only encrypted atts!)
        alice_hash = compute_subject_key_hash("t_er", "alice")
        await repo.create_subject_key(
            alice,
            SubjectKeyRecord(
                id="skey_alice_v1",
                tenant_id="t_er",
                subject_id_hash=alice_hash,
                wrapped_dek="wrapped_secret_dek",
                dek_nonce="nonce_123456",
            ),
        )

        att_team_enc = _make_attachment(
            att_id="att_team_enc",
            tenant_id="t_er",
            space_id="team:ops",
            subject_id="alice",
            visibility=Visibility.TEAM,
            uri_path="mem://team/ops/attachments/att_team_enc",
            byte_size=10_000,
            sha256="a1" * 32,
            storage_backend="s3",
            blob_uri="memohub/attachments/t_er/h/att_team_enc.enc",
            encrypted=True,
            kek_id="master-v1",
            subject_key_hash=alice_hash,
        )
        att_team_softdel = _make_attachment(
            att_id="att_team_softdel",
            tenant_id="t_er",
            space_id="team:ops",
            subject_id="alice",
            visibility=Visibility.TEAM,
            uri_path="mem://team/ops/attachments/att_team_softdel",
            byte_size=5_000,
            sha256="a2" * 32,
            encrypted=False,
        )
        att_personal_enc = _make_attachment(
            att_id="att_personal_enc",
            tenant_id="t_er",
            space_id="personal:alice",
            subject_id="alice",
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/alice/attachments/att_personal_enc",
            byte_size=7_500,
            sha256="a3" * 32,
            encrypted=True,
            kek_id="master-v1",
            subject_key_hash=alice_hash,
        )
        att_bob = _make_attachment(
            att_id="att_bob_keep",
            tenant_id="t_er",
            space_id="team:ops",
            subject_id="bob",
            agent_id="ag_bob",
            visibility=Visibility.TEAM,
            uri_path="mem://team/ops/attachments/att_bob_keep",
            byte_size=3_000,
            sha256="b1" * 32,
        )
        await repo.insert_attachment(alice, att_team_enc)
        await repo.insert_attachment(alice, att_team_softdel)
        await repo.insert_attachment(alice, att_personal_enc)
        await repo.insert_attachment(bob, att_bob)

        # Check storage_bytes sums all active attachments without inflating active_memories
        month_start = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
        usage1 = await repo.get_tenant_resource_usage("t_er", month_start=month_start)
        assert usage1.active_memories == 0
        assert usage1.storage_bytes == 10_000 + 5_000 + 7_500 + 3_000

        # Soft-deleting removes byte_size from storage_bytes, while row still exists for erasure
        assert await repo.soft_delete_attachment(alice, "att_team_softdel") is True
        usage2 = await repo.get_tenant_resource_usage("t_er", month_start=month_start)
        assert usage2.storage_bytes == 10_000 + 7_500 + 3_000

        # list_subject_attachments_for_erasure ACL & personal-space exclusion
        assert await repo.list_subject_attachments_for_erasure(bob, None, "alice") == []
        assert await repo.list_subject_attachments_for_erasure(other_tenant, None, "alice") == []
        assert (
            await repo.list_subject_attachments_for_erasure(admin, "personal:alice", "alice") == []
        )
        admin_scope_atts = await repo.list_subject_attachments_for_erasure(admin, None, "alice")
        assert {a.id for a in admin_scope_atts} == {"att_team_enc", "att_team_softdel"}
        alice_personal_atts = await repo.list_subject_attachments_for_erasure(
            alice, "personal:alice", "alice"
        )
        assert [a.id for a in alice_personal_atts] == ["att_personal_enc"]

        # Admin global erasure excludes personal:alice -> DEK MUST NOT be shredded yet!
        admin_preview = await repo.preview_subject_erasure(admin, None, "alice")
        assert admin_preview["memory_attachments"] == 2
        assert admin_preview["active_keys"] == 0

        admin_erased = await repo.cascade_erase_subject(admin, None, "alice")
        assert admin_erased["memory_attachments"] == 2
        assert admin_erased["destroyed_keys"] == 0

        admin_residue = await repo.verify_subject_erasure_residue(admin, None, "alice")
        assert len(admin_residue) == 25
        assert admin_residue["memory_attachments"] == 0
        assert sum(admin_residue.values()) == 0

        # Alice's personal encrypted attachment + DEK survive intact
        assert await repo.get_attachment(alice, "att_personal_enc") is not None
        assert await repo.list_active_subject_key_ids(alice, "alice") == ["skey_alice_v1"]

        # Now Alice erases personal:alice -> last encrypted attachment removed -> DEK shredded!
        pers_preview = await repo.preview_subject_erasure(alice, "personal:alice", "alice")
        assert pers_preview["memory_attachments"] == 1
        assert pers_preview["active_keys"] == 1

        pers_erased = await repo.cascade_erase_subject(alice, "personal:alice", "alice")
        assert pers_erased["memory_attachments"] == 1
        assert pers_erased["destroyed_keys"] == 1

        pers_residue = await repo.verify_subject_erasure_residue(alice, "personal:alice", "alice")
        assert len(pers_residue) == 25
        assert pers_residue["memory_attachments"] == 0
        assert pers_residue["active_subject_keys"] == 0
        assert sum(pers_residue.values()) == 0
        assert await repo.list_active_subject_key_ids(alice, "alice") == []

        # Direct SQL verification: 0 rows for Alice, Bob's control attachment & usage intact
        assert repo._conn is not None
        alice_cnt = repo._conn.execute(
            "SELECT COUNT(*) FROM memory_attachments "
            "WHERE tenant_id = 't_er' AND subject_id = 'alice'"
        ).fetchone()[0]
        assert alice_cnt == 0
        assert await repo.get_attachment(bob, "att_bob_keep") is not None
        usage3 = await repo.get_tenant_resource_usage("t_er", month_start=month_start)
        assert usage3.storage_bytes == 3_000
    finally:
        await repo.close()


async def test_postgres_attachment_methods_rls_acl_and_placeholders_mock() -> None:
    """Verify all 7 PostgresRepository attachment methods bind RLS first and balance %s params."""
    pool = _PgFakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(tenant_id="t_pg", user_id="alice", agent_id="ag_a", roles=["member"])
    admin = RequestContext(tenant_id="t_pg", user_id="boss", agent_id="ag_boss", roles=["admin"])
    att = _make_attachment(
        att_id="att_pg_1",
        tenant_id="t_pg",
        space_id="team:eng",
        subject_id="alice",
        agent_id="ag_a",
        visibility=Visibility.TEAM,
        uri_path="mem://team/eng/attachments/att_pg_1",
        filename="会议录音.mp3",
        media_type="audio/mpeg",
        modality=AttachmentModality.AUDIO,
        byte_size=8192,
        sha256="c" * 64,
        storage_backend="s3",
        blob_uri="memohub/attachments/t_pg/h/att_pg_1.enc",
        encrypted=True,
        kek_id="master-v1",
        tags=["meeting"],
        metadata={"duration_s": 120},
    )
    row = _attachment_to_pg_row(att)

    # 1. insert_attachment
    pool.fetchone_queue.extend([{"kind": "team", "owner_id": "alice", "has_write_acl": True}, row])
    stored = await repo.insert_attachment(alice, att)
    assert stored.id == "att_pg_1" and stored.tags == ["meeting"]
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg",))
    ins_sql, ins_params = pool.executed[2]
    assert "INSERT INTO memory_attachments" in ins_sql
    assert isinstance(ins_params[24], Jsonb)  # matched_guard_rules_json
    assert isinstance(ins_params[28], Jsonb)  # tags_json
    assert isinstance(ins_params[29], Jsonb)  # metadata_json
    _assert_pg_placeholders_balanced(pool)

    # RLS InsufficientPrivilege -> PermissionError; UniqueViolation -> ConflictError
    for exc_cls, expected_cls in (
        (psycopg.errors.InsufficientPrivilege, PermissionError),
        (psycopg.errors.UniqueViolation, ConflictError),
    ):

        def _raise_on_insert(sql: str, _params: Any, _cls: Any = exc_cls) -> None:
            if "INSERT INTO memory_attachments" in sql:
                raise _cls("pg error")

        pool.fetchone_queue.append({"kind": "team", "owner_id": "alice", "has_write_acl": True})
        pool.on_execute = _raise_on_insert
        try:
            with pytest.raises(expected_cls):
                await repo.insert_attachment(alice, att)
        finally:
            pool.on_execute = None

    # 2. get_attachment
    pool.executed.clear()
    pool.fetchone_queue.append(row)
    got = await repo.get_attachment(alice, "att_pg_1")
    assert got is not None and got.filename == "会议录音.mp3"
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg",))
    assert "FROM memory_attachments att" in pool.executed[1][0]
    assert "att.visibility = 'private'" in pool.executed[1][0]
    _assert_pg_placeholders_balanced(pool)

    # 3. get_attachment_by_sha256 (empty sha returns None without DB query)
    pool.executed.clear()
    assert await repo.get_attachment_by_sha256(alice, "team:eng", "alice", "") is None
    assert pool.executed == []
    pool.fetchone_queue.append(row)
    by_sha = await repo.get_attachment_by_sha256(alice, "team:eng", "alice", "c" * 64)
    assert by_sha is not None and by_sha.id == "att_pg_1"
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg",))
    assert "att.sha256 = %s" in pool.executed[1][0]
    _assert_pg_placeholders_balanced(pool)

    # 4. list_attachments
    pool.executed.clear()
    pool.fetchone_queue.append({"total": 1})
    pool.fetchall_queue.append([row])
    items, total = await repo.list_attachments(
        alice,
        "team:eng",
        modality=AttachmentModality.AUDIO,
        parse_status=AttachmentParseStatus.PENDING,
        limit=10,
        offset=5,
    )
    assert total == 1 and [a.id for a in items] == ["att_pg_1"]
    assert "att.modality = %s" in pool.executed[1][0]
    assert "att.parse_status = %s" in pool.executed[1][0]
    assert "LIMIT %s OFFSET %s" in pool.executed[2][0]
    _assert_pg_placeholders_balanced(pool)

    # 5. update_attachment_parse_state
    pool.executed.clear()
    updated_row = dict(row, parse_status="done", parser_provider="asr:openai", parse_error=None)
    pool.fetchone_queue.extend(
        [
            {"id": "att_pg_1", "space_id": "team:eng"},
            {"kind": "team", "owner_id": "alice"},
            {"?column?": 1},
            updated_row,
        ]
    )
    upd = await repo.update_attachment_parse_state(
        alice,
        "att_pg_1",
        parse_status=AttachmentParseStatus.DONE,
        parser_provider="asr:openai",
        extracted_text="[00:01] 确认发布",
        summary_l0="发布确认",
        pii_redacted=False,
        matched_guard_rules=[],
        resource_id="res_1",
        source_id="src_1",
        metadata={"segments": 1},
    )
    assert upd is not None and upd.parse_status == AttachmentParseStatus.DONE
    assert "FOR UPDATE" in pool.executed[1][0]
    upd_sql, upd_params = pool.executed[4]
    assert "UPDATE memory_attachments" in upd_sql
    assert "parse_error = NULL" in upd_sql
    assert "RETURNING *" in upd_sql
    assert any(isinstance(p, Jsonb) for p in upd_params)
    _assert_pg_placeholders_balanced(pool)

    # 6. soft_delete_attachment
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {"id": "att_pg_1", "space_id": "team:eng"},
            {"kind": "team", "owner_id": "alice"},
            {"?column?": 1},
        ]
    )
    pool.next_rowcount = 1
    assert await repo.soft_delete_attachment(alice, "att_pg_1") is True
    assert "FOR UPDATE" in pool.executed[1][0]
    assert "SET status = 'deleted'" in pool.executed[4][0]
    _assert_pg_placeholders_balanced(pool)

    # 7. list_subject_attachments_for_erasure
    pool.executed.clear()
    pool.fetchall_queue.append([row])
    erasure_atts = await repo.list_subject_attachments_for_erasure(admin, None, "alice")
    assert [a.id for a in erasure_atts] == ["att_pg_1"]
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg",))
    assert "LEFT(memory_attachments.space_id, 9) != 'personal:'" in pool.executed[1][0]
    _assert_pg_placeholders_balanced(pool)

    # 8. can_write_attachment + filtered get_attachment_by_sha256
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {"id": "att_pg_1", "space_id": "team:eng"},
            {"kind": "team", "owner_id": "alice"},
            {"?column?": 1},
        ]
    )
    assert await repo.can_write_attachment(alice, "att_pg_1") is True
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg",))
    _assert_pg_placeholders_balanced(pool)

    pool.executed.clear()
    pool.fetchone_queue.append(row)
    filtered = await repo.get_attachment_by_sha256(
        alice,
        "team:eng",
        "alice",
        "c" * 64,
        visibility=Visibility.TEAM,
        agent_id="ag_a",
        uri_prefix="mem://team/eng",
        exclude_failed=True,
    )
    assert filtered is not None and filtered.id == "att_pg_1"
    assert "att.visibility = %s" in pool.executed[1][0]
    assert "att.parse_status != %s" in pool.executed[1][0]
    _assert_pg_placeholders_balanced(pool)

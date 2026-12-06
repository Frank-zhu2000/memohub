"""v1.2-M2 TDD suite: sync connector/cursor storage, 4-tier ACL, anti-laundering & 25-table RLS."""

from __future__ import annotations

import inspect
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from memohub.exceptions import ConflictError, InvalidInputError
from memohub.models import (
    AclEntry,
    AclPermission,
    ConnectorKind,
    ConnectorStatus,
    FactType,
    MemoryItem,
    MemorySource,
    RequestContext,
    SpaceKind,
    SpaceRecord,
    SyncConnectorRecord,
    SyncCursorRecord,
    SyncCursorStatus,
    Visibility,
)
from memohub.storage.base import StorageRepository
from memohub.storage.postgres_repo import PostgresRepository, render_postgres_migration_sql
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import deterministic_embed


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


def _make_connector(
    *,
    conn_id: str,
    tenant_id: str = "t1",
    space_id: str = "team:sec",
    subject_id: str = "alice",
    agent_id: str = "ag_alpha",
    kind: ConnectorKind = ConnectorKind.WATCH,
    name: str = "local-docs",
    visibility: Visibility = Visibility.PRIVATE,
    uri_path: str | None = None,
    credential_ref: str | None = None,
    config: dict[str, Any] | None = None,
    status: ConnectorStatus = ConnectorStatus.ACTIVE,
    last_sync_at: datetime | None = None,
    last_error: str | None = None,
    created_by: str = "",
    created_at: datetime | None = None,
) -> SyncConnectorRecord:
    ts = created_at or datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
    return SyncConnectorRecord(
        id=conn_id,
        tenant_id=tenant_id,
        space_id=space_id,
        subject_id=subject_id,
        agent_id=agent_id,
        kind=kind,
        name=name,
        visibility=visibility,
        uri_path=uri_path or f"mem://team/sec/connectors/{conn_id}/",
        credential_ref=credential_ref,
        config=dict(config or {}),
        status=status,
        last_sync_at=last_sync_at,
        last_error=last_error,
        created_by=created_by,
        created_at=ts,
        updated_at=ts,
    )


def _make_cursor(
    *,
    cur_id: str,
    connector_id: str,
    tenant_id: str = "t1",
    space_id: str = "team:sec",
    subject_id: str = "alice",
    external_id: str = "file:README.md",
    external_etag: str = "etag-1",
    content_sha256: str = "a" * 64,
    resource_id: str | None = "res_1",
    attachment_id: str | None = None,
    source_id: str | None = "src_1",
    uri_path: str = "mem://connectors/watch/README.md",
    status: SyncCursorStatus = SyncCursorStatus.ACTIVE,
    last_synced_at: datetime | None = None,
    tombstoned_at: datetime | None = None,
    metadata: dict[str, Any] | None = None,
) -> SyncCursorRecord:
    return SyncCursorRecord(
        id=cur_id,
        tenant_id=tenant_id,
        connector_id=connector_id,
        space_id=space_id,
        subject_id=subject_id,
        external_id=external_id,
        external_etag=external_etag,
        content_sha256=content_sha256,
        resource_id=resource_id,
        attachment_id=attachment_id,
        source_id=source_id,
        uri_path=uri_path,
        status=status,
        last_synced_at=last_synced_at or datetime(2026, 12, 6, 10, 0, tzinfo=UTC),
        tombstoned_at=tombstoned_at,
        metadata=dict(metadata or {}),
    )


def _connector_to_pg_row(conn: SyncConnectorRecord, *, cursor_count: int = 0) -> dict[str, Any]:
    return {
        "id": conn.id,
        "tenant_id": conn.tenant_id,
        "space_id": conn.space_id,
        "subject_id": conn.subject_id,
        "agent_id": conn.agent_id,
        "kind": conn.kind.value,
        "name": conn.name,
        "visibility": conn.visibility.value,
        "uri_path": conn.uri_path,
        "credential_ref": conn.credential_ref,
        "config_json": dict(conn.config),
        "status": conn.status.value,
        "last_sync_at": conn.last_sync_at,
        "last_error": conn.last_error,
        "cursor_count": cursor_count,
        "created_by": conn.created_by or conn.subject_id,
        "created_at": conn.created_at,
        "updated_at": conn.updated_at,
    }


def _cursor_to_pg_row(cur: SyncCursorRecord) -> dict[str, Any]:
    return {
        "id": cur.id,
        "tenant_id": cur.tenant_id,
        "connector_id": cur.connector_id,
        "space_id": cur.space_id,
        "subject_id": cur.subject_id,
        "external_id": cur.external_id,
        "external_etag": cur.external_etag,
        "content_sha256": cur.content_sha256,
        "resource_id": cur.resource_id,
        "attachment_id": cur.attachment_id,
        "source_id": cur.source_id,
        "uri_path": cur.uri_path,
        "status": cur.status.value,
        "last_synced_at": cur.last_synced_at,
        "tombstoned_at": cur.tombstoned_at,
        "metadata_json": dict(cur.metadata),
    }


def _memory_to_pg_row(item: MemoryItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "tenant_id": item.tenant_id,
        "space_id": item.space_id,
        "user_id": item.user_id,
        "agent_id": item.agent_id,
        "visibility": item.visibility.value,
        "uri_path": item.uri_path,
        "layer": item.layer.value,
        "fact_type": item.fact_type.value,
        "text": item.text,
        "summary_l0": item.summary_l0,
        "content_hash": item.content_hash,
        "fts_tokens": item.fts_tokens or "连接器 记忆",
        "attrs_json": dict(item.attrs),
        "valid_from": item.valid_from,
        "valid_to": item.valid_to,
        "recorded_at": item.recorded_at,
        "expired_at": item.expired_at,
        "mentioned_at": item.mentioned_at,
        "confidence": item.confidence,
        "proof_count": item.proof_count,
        "status": item.status.value,
        "extractor_model": item.extractor_model,
        "prompt_version": item.prompt_version,
        "version": item.version,
    }


def test_storage_repository_connector_contract_and_25_pg_force_rls_tables() -> None:
    """Verify 102 abstract StorageRepository methods & 25 FORCE RLS tables in PG DDL."""
    abstracts = StorageRepository.__abstractmethods__
    assert len(abstracts) == 102

    expected_methods = (
        "upsert_sync_connector",
        "get_sync_connector",
        "list_sync_connectors",
        "delete_sync_connector",
        "upsert_sync_cursor",
        "list_sync_cursors",
        "tombstone_sync_cursors",
        "list_active_memories_by_source",
    )
    for name in expected_methods:
        assert name in abstracts, f"Missing abstract method {name}"
        base_fn = getattr(StorageRepository, name)
        assert inspect.iscoroutinefunction(base_fn)
        assert getattr(SqliteRepository, name) is not base_fn
        assert getattr(PostgresRepository, name) is not base_fn

    sig_list_conn = inspect.signature(StorageRepository.list_sync_connectors)
    assert list(sig_list_conn.parameters) == ["self", "ctx", "space_id", "kind", "limit", "offset"]
    assert sig_list_conn.parameters["kind"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig_list_conn.parameters["limit"].default == 100
    assert sig_list_conn.parameters["offset"].default == 0

    sig_list_cur = inspect.signature(StorageRepository.list_sync_cursors)
    assert list(sig_list_cur.parameters) == [
        "self",
        "ctx",
        "connector_id",
        "status",
        "limit",
        "offset",
    ]
    assert sig_list_cur.parameters["status"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig_list_cur.parameters["limit"].default == 500
    assert sig_list_cur.parameters["offset"].default == 0

    sig_tomb = inspect.signature(StorageRepository.tombstone_sync_cursors)
    assert list(sig_tomb.parameters) == ["self", "ctx", "connector_id", "external_ids"]

    sig_src_mems = inspect.signature(StorageRepository.list_active_memories_by_source)
    assert list(sig_src_mems.parameters) == ["self", "ctx", "space_id", "source_id"]

    assert len(PostgresRepository._TENANT_TABLES) == 25
    assert "sync_connectors" in PostgresRepository._TENANT_TABLES
    assert "sync_cursors" in PostgresRepository._TENANT_TABLES

    ddl = render_postgres_migration_sql(1024)
    for tbl in ("sync_connectors", "sync_cursors"):
        assert f"CREATE TABLE IF NOT EXISTS {tbl}" in ddl
        assert f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY" in ddl
        assert f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY" in ddl
        assert f"CREATE POLICY {tbl}_tenant_isolation ON {tbl}" in ddl
    assert "UNIQUE (tenant_id, space_id, kind, name)" in ddl
    assert "UNIQUE (tenant_id, connector_id, external_id)" in ddl


async def test_sqlite_connector_crud_cursors_tombstone_reopen_and_secret_guards(
    tmp_path: Path,
) -> None:
    """Verify CRUD, secret validation, cursor lifecycle, tombstone/reactivation & disk reopen."""
    db_file = tmp_path / "同步连接器_中文" / "memohub.db"
    repo = SqliteRepository(str(db_file), embedding_dim=16)
    await repo.init_schema()
    try:
        alice = RequestContext(
            tenant_id="t_crud", user_id="alice", agent_id="ag_a", roles=["member"]
        )
        other_tenant = RequestContext(
            tenant_id="t_other", user_id="alice", agent_id="ag_a", roles=["admin"]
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

        # Repository precondition rejects plaintext credential_ref / secret config even via bypass
        bypass_cred = SyncConnectorRecord.model_construct(
            id="conn_bad_cred",
            tenant_id="t_crud",
            space_id="personal:alice",
            subject_id="alice",
            agent_id="ag_a",
            kind=ConnectorKind.GITHUB,
            name="bad-cred",
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/alice/connectors/",
            credential_ref="ghp_plaintext_secret_123456",
            config={},
            status=ConnectorStatus.ACTIVE,
            created_at=datetime(2026, 12, 6, 8, 0, tzinfo=UTC),
            updated_at=datetime(2026, 12, 6, 8, 0, tzinfo=UTC),
        )
        with pytest.raises(InvalidInputError):
            await repo.upsert_sync_connector(alice, bypass_cred)

        bypass_cfg = SyncConnectorRecord.model_construct(
            id="conn_bad_cfg",
            tenant_id="t_crud",
            space_id="personal:alice",
            subject_id="alice",
            agent_id="ag_a",
            kind=ConnectorKind.WATCH,
            name="bad-cfg",
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/alice/connectors/",
            credential_ref="env:GOOD_TOKEN",
            config={"nested": {"api_key": "sk-live-secret"}},
            status=ConnectorStatus.ACTIVE,
            created_at=datetime(2026, 12, 6, 8, 0, tzinfo=UTC),
            updated_at=datetime(2026, 12, 6, 8, 0, tzinfo=UTC),
        )
        with pytest.raises(InvalidInputError):
            await repo.upsert_sync_connector(alice, bypass_cfg)

        t0 = datetime(2026, 12, 6, 8, 0, tzinfo=UTC)
        t1 = t0 + timedelta(minutes=5)
        t2 = t0 + timedelta(minutes=10)
        c_watch = _make_connector(
            conn_id="conn_watch_1",
            tenant_id="t_crud",
            space_id="personal:alice",
            subject_id="alice",
            agent_id="ag_a",
            kind=ConnectorKind.WATCH,
            name="笔记目录",
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/alice/connectors/watch/",
            credential_ref="env:WATCH_SYNC_TOKEN",
            config={"root": "notes", "interval_s": 5},
            created_at=t0,
        )
        c_git = _make_connector(
            conn_id="conn_git_1",
            tenant_id="t_crud",
            space_id="personal:alice",
            subject_id="alice",
            agent_id="ag_a",
            kind=ConnectorKind.GIT,
            name="主仓库",
            visibility=Visibility.PRIVATE,
            uri_path="mem://personal/alice/connectors/git/",
            config={"max_commits": 50},
            created_at=t1,
        )
        saved_watch = await repo.upsert_sync_connector(alice, c_watch)
        saved_git = await repo.upsert_sync_connector(alice, c_git)
        assert saved_watch.id == "conn_watch_1"
        assert saved_watch.name == "笔记目录"
        assert saved_watch.credential_ref == "env:WATCH_SYNC_TOKEN"
        assert saved_watch.created_by == "alice"
        assert saved_watch.cursor_count == 0
        assert saved_watch.last_sync_at is None
        assert saved_git.kind == ConnectorKind.GIT

        # Duplicate PK with different name raises ConflictError; cross-tenant raises PermissionError
        with pytest.raises(ConflictError):
            await repo.upsert_sync_connector(
                alice, c_watch.model_copy(update={"name": "different-name"})
            )
        with pytest.raises(PermissionError):
            await repo.upsert_sync_connector(
                other_tenant,
                c_watch.model_copy(update={"tenant_id": "t_other", "name": "other-name"}),
            )

        # Upsert cursors -> bumps connector last_sync_at, updated_at, and live cursor_count
        cur1 = await repo.upsert_sync_cursor(
            alice,
            _make_cursor(
                cur_id="cur_1",
                connector_id="conn_watch_1",
                tenant_id="t_crud",
                space_id="personal:alice",
                subject_id="alice",
                external_id="file:docs/指南.md",
                content_sha256="1" * 64,
                resource_id="res_doc_1",
                source_id="src_doc_1",
                uri_path="mem://personal/alice/connectors/watch/docs/指南.md",
                last_synced_at=t1,
                metadata={"bytes": 128},
            ),
        )
        cur2 = await repo.upsert_sync_cursor(
            alice,
            _make_cursor(
                cur_id="cur_2",
                connector_id="conn_watch_1",
                tenant_id="t_crud",
                space_id="personal:alice",
                subject_id="alice",
                external_id="file:img/图.png",
                content_sha256="2" * 64,
                resource_id="res_img_1",
                attachment_id="att_img_1",
                source_id="src_img_1",
                uri_path="mem://personal/alice/connectors/watch/img/图.png",
                last_synced_at=t2,
            ),
        )
        assert cur1.status == SyncCursorStatus.ACTIVE and cur1.tombstoned_at is None
        assert cur2.attachment_id == "att_img_1"

        got_watch = await repo.get_sync_connector(alice, "conn_watch_1")
        assert got_watch is not None
        assert got_watch.cursor_count == 2
        assert got_watch.last_sync_at is not None

        # Upsert existing connector by (tenant, space, kind, name) preserves id/created_by/last_sync
        re_upserted = await repo.upsert_sync_connector(
            alice,
            _make_connector(
                conn_id="conn_watch_new_uuid_ignored",
                tenant_id="t_crud",
                space_id="personal:alice",
                subject_id="alice",
                agent_id="ag_a",
                kind=ConnectorKind.WATCH,
                name="笔记目录",
                visibility=Visibility.PRIVATE,
                uri_path="mem://personal/alice/connectors/watch/",
                credential_ref="env:WATCH_SYNC_TOKEN_V2",
                config={"root": "notes", "interval_s": 10},
                status=ConnectorStatus.PAUSED,
                last_sync_at=None,
                last_error="temporary_pause",
            ),
        )
        assert re_upserted.id == "conn_watch_1"
        assert re_upserted.created_by == "alice"
        assert re_upserted.created_at == saved_watch.created_at
        assert re_upserted.last_sync_at == got_watch.last_sync_at
        assert re_upserted.cursor_count == 2
        assert re_upserted.credential_ref == "env:WATCH_SYNC_TOKEN_V2"
        assert re_upserted.status == ConnectorStatus.PAUSED
        assert re_upserted.last_error == "temporary_pause"

        # List connectors with kind filter & pagination
        all_conns, total_conns = await repo.list_sync_connectors(
            alice, "personal:alice", limit=1, offset=0
        )
        assert total_conns == 2 and [c.id for c in all_conns] == ["conn_git_1"]
        watch_only, watch_total = await repo.list_sync_connectors(
            alice, "personal:alice", kind=ConnectorKind.WATCH
        )
        assert watch_total == 1 and watch_only[0].cursor_count == 2
        assert await repo.list_sync_connectors(alice, "personal:alice", limit=0) == ([], 0)

        # List cursors ordered by last_synced_at DESC, id DESC + pagination
        page1, total_cur = await repo.list_sync_cursors(alice, "conn_watch_1", limit=1, offset=0)
        assert total_cur == 2 and [c.id for c in page1] == ["cur_2"]
        page2, _ = await repo.list_sync_cursors(alice, "conn_watch_1", limit=1, offset=1)
        assert [c.id for c in page2] == ["cur_1"]
        assert await repo.list_sync_cursors(alice, "conn_watch_1", limit=0) == ([], 0)

        # Tombstone cur_1 -> status='tombstoned', tombstoned_at set, cursor_count drops 2 -> 1
        tombstoned = await repo.tombstone_sync_cursors(
            alice, "conn_watch_1", ["file:docs/指南.md", "file:nonexistent.md"]
        )
        assert [c.id for c in tombstoned] == ["cur_1"]
        assert tombstoned[0].status == SyncCursorStatus.TOMBSTONED
        assert tombstoned[0].tombstoned_at is not None
        assert tombstoned[0].resource_id == "res_doc_1"
        assert tombstoned[0].source_id == "src_doc_1"
        # Re-tombstoning the same ID is idempotent (returns [])
        assert await repo.tombstone_sync_cursors(alice, "conn_watch_1", ["file:docs/指南.md"]) == []

        after_tomb = await repo.get_sync_connector(alice, "conn_watch_1")
        assert after_tomb is not None and after_tomb.cursor_count == 1
        active_curs, active_tot = await repo.list_sync_cursors(
            alice, "conn_watch_1", status=SyncCursorStatus.ACTIVE
        )
        tomb_curs, tomb_tot = await repo.list_sync_cursors(
            alice, "conn_watch_1", status=SyncCursorStatus.TOMBSTONED
        )
        assert active_tot == 1 and [c.id for c in active_curs] == ["cur_2"]
        assert tomb_tot == 1 and [c.id for c in tomb_curs] == ["cur_1"]

        # Re-upserting tombstoned external_id resets status='active' & tombstoned_at=None!
        revived = await repo.upsert_sync_cursor(
            alice,
            _make_cursor(
                cur_id="cur_1_new_uuid_ignored",
                connector_id="conn_watch_1",
                tenant_id="t_crud",
                space_id="personal:alice",
                subject_id="alice",
                external_id="file:docs/指南.md",
                content_sha256="3" * 64,
                resource_id="res_doc_1_v2",
                source_id="src_doc_1_v2",
                status=SyncCursorStatus.TOMBSTONED,
                tombstoned_at=t2,
                last_synced_at=t2 + timedelta(minutes=1),
            ),
        )
        assert revived.id == "cur_1"
        assert revived.status == SyncCursorStatus.ACTIVE
        assert revived.tombstoned_at is None
        assert revived.content_sha256 == "3" * 64
        assert revived.resource_id == "res_doc_1_v2"
    finally:
        await repo.close()

    # Reopen from disk to verify persistence & atomic delete_sync_connector cascade
    repo2 = SqliteRepository(str(db_file), embedding_dim=16)
    await repo2.init_schema()
    try:
        alice = RequestContext(
            tenant_id="t_crud", user_id="alice", agent_id="ag_a", roles=["member"]
        )
        reopened = await repo2.get_sync_connector(alice, "conn_watch_1")
        assert reopened is not None
        assert reopened.name == "笔记目录"
        assert reopened.cursor_count == 2
        assert reopened.credential_ref == "env:WATCH_SYNC_TOKEN_V2"

        assert await repo2.delete_sync_connector(alice, "conn_watch_1") is True
        assert await repo2.delete_sync_connector(alice, "conn_watch_1") is False
        assert await repo2.get_sync_connector(alice, "conn_watch_1") is None
        assert await repo2.list_sync_cursors(alice, "conn_watch_1") == ([], 0)
        assert repo2._conn is not None
        assert (
            repo2._conn.execute(
                "SELECT COUNT(*) FROM sync_cursors WHERE connector_id = 'conn_watch_1'"
            ).fetchone()[0]
            == 0
        )
    finally:
        await repo2.close()


async def test_sqlite_connector_four_tier_acl_team_anti_laundering_and_cross_tenant_zero_leaks(
    tmp_path: Path,
) -> None:
    """Verify 4-tier SQL ACL, TEAM owner/admin anti-laundering guard & cross-tenant = 0."""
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
        bob_ro = RequestContext(tenant_id="t1", user_id="bob", agent_id="ag_bob", roles=["member"])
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
        await repo.ensure_space(
            alice_a,
            SpaceRecord(
                id="personal:alice", tenant_id="t1", kind=SpaceKind.PERSONAL, owner_id="alice"
            ),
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

        # Anti-laundering: regular member WITH space-wide WRITE ACL CANNOT create TEAM connector!
        with pytest.raises(PermissionError):
            await repo.upsert_sync_connector(
                carol_rw,
                _make_connector(
                    conn_id="conn_carol_launder",
                    subject_id="carol",
                    agent_id="ag_carol",
                    name="carol-team-launder",
                    visibility=Visibility.TEAM,
                ),
            )
        # Non-owner member cannot write into another user's personal space (even admin!)
        for bad_pers in (admin, owner, outsider):
            with pytest.raises(PermissionError):
                await repo.upsert_sync_connector(
                    bad_pers,
                    _make_connector(
                        conn_id="conn_pers_bad",
                        space_id="personal:alice",
                        subject_id=bad_pers.user_id,
                        agent_id=bad_pers.agent_id,
                        name="bad-pers",
                        visibility=Visibility.PRIVATE,
                    ),
                )

        # Create 5 connectors across all 4 tiers + LIKE wildcard trap (inc_1 vs incX1)
        c_priv = await repo.upsert_sync_connector(
            alice_a,
            _make_connector(
                conn_id="c_priv",
                subject_id="alice",
                agent_id="ag_alpha",
                name="priv-watch",
                visibility=Visibility.PRIVATE,
                uri_path="mem://private/alice/connectors/",
            ),
        )
        c_agent = await repo.upsert_sync_connector(
            alice_a,
            _make_connector(
                conn_id="c_agent",
                subject_id="alice",
                agent_id="ag_alpha",
                name="agent-watch",
                visibility=Visibility.AGENT,
                uri_path="mem://agent/ag_alpha/connectors/",
            ),
        )
        # Space owner (non-admin) & tenant admin CAN create TEAM connectors
        c_team = await repo.upsert_sync_connector(
            owner,
            _make_connector(
                conn_id="c_team",
                subject_id="lead",
                agent_id="ag_lead",
                name="team-watch",
                visibility=Visibility.TEAM,
                uri_path="mem://team/sec/connectors/",
            ),
        )
        c_rest_ok = await repo.upsert_sync_connector(
            alice_a,
            _make_connector(
                conn_id="c_rest_ok",
                subject_id="alice",
                agent_id="ag_alpha",
                name="rest-inc1",
                visibility=Visibility.RESTRICTED,
                uri_path="mem://team/sec/inc_1/connectors/",
            ),
        )
        c_rest_trap = await repo.upsert_sync_connector(
            admin,
            _make_connector(
                conn_id="c_rest_trap",
                subject_id="boss",
                agent_id="ag_boss",
                name="rest-incX1",
                visibility=Visibility.RESTRICTED,
                uri_path="mem://team/sec/incX1/connectors/",
            ),
        )

        # Hijack / overwrite protection on existing (tenant, space, kind, name)
        with pytest.raises(PermissionError):
            await repo.upsert_sync_connector(
                admin,
                _make_connector(
                    conn_id="hijack_priv",
                    subject_id="boss",
                    agent_id="ag_boss",
                    name="priv-watch",
                    visibility=Visibility.TEAM,
                ),
            )
        with pytest.raises(PermissionError):
            await repo.upsert_sync_connector(
                alice_b,
                _make_connector(
                    conn_id="hijack_agent",
                    subject_id="alice",
                    agent_id="ag_beta",
                    name="agent-watch",
                    visibility=Visibility.AGENT,
                ),
            )
        with pytest.raises(PermissionError):
            await repo.upsert_sync_connector(
                carol_rw,
                _make_connector(
                    conn_id="hijack_team",
                    subject_id="carol",
                    agent_id="ag_carol",
                    name="team-watch",
                    visibility=Visibility.PRIVATE,
                ),
            )
        with pytest.raises(PermissionError):
            await repo.upsert_sync_connector(
                alice_a,
                _make_connector(
                    conn_id="bad_rest_prefix",
                    subject_id="alice",
                    agent_id="ag_alpha",
                    name="rest-forbidden",
                    visibility=Visibility.RESTRICTED,
                    uri_path="mem://team/sec/incX1/forbidden/",
                ),
            )

        # Seed one cursor on each connector
        await repo.upsert_sync_cursor(
            alice_a, _make_cursor(cur_id="cur_priv", connector_id=c_priv.id, external_id="p1")
        )
        await repo.upsert_sync_cursor(
            alice_a, _make_cursor(cur_id="cur_agent", connector_id=c_agent.id, external_id="a1")
        )
        await repo.upsert_sync_cursor(
            owner,
            _make_cursor(
                cur_id="cur_team", connector_id=c_team.id, subject_id="lead", external_id="t1"
            ),
        )
        await repo.upsert_sync_cursor(
            alice_a, _make_cursor(cur_id="cur_rok", connector_id=c_rest_ok.id, external_id="r1")
        )
        await repo.upsert_sync_cursor(
            admin,
            _make_cursor(
                cur_id="cur_rtrap",
                connector_id=c_rest_trap.id,
                subject_id="boss",
                external_id="rt1",
            ),
        )

        # 1. PRIVATE: only Alice (any agent); admin & owner blocked
        assert await repo.get_sync_connector(alice_a, c_priv.id) is not None
        assert await repo.get_sync_connector(alice_b, c_priv.id) is not None
        for blocked in (admin, owner, bob_ro, carol_rw, outsider, other_tenant_admin):
            assert await repo.get_sync_connector(blocked, c_priv.id) is None
            assert await repo.list_sync_cursors(blocked, c_priv.id) == ([], 0)
        for same_tenant_blocked in (admin, owner, bob_ro, carol_rw, outsider):
            with pytest.raises(PermissionError):
                await repo.upsert_sync_cursor(
                    same_tenant_blocked,
                    _make_cursor(
                        cur_id="bad_cur_p",
                        connector_id=c_priv.id,
                        space_id="team:wrong",
                        subject_id=same_tenant_blocked.user_id,
                    ),
                )
            with pytest.raises(PermissionError):
                await repo.tombstone_sync_cursors(same_tenant_blocked, c_priv.id, ["p1"])
            with pytest.raises(PermissionError):
                await repo.delete_sync_connector(same_tenant_blocked, c_priv.id)

        # 2. AGENT: strictly ag_alpha
        assert await repo.get_sync_connector(alice_a, c_agent.id) is not None
        for blocked in (alice_b, admin, owner, bob_ro, outsider, other_tenant_admin):
            assert await repo.get_sync_connector(blocked, c_agent.id) is None
            assert await repo.list_sync_cursors(blocked, c_agent.id) == ([], 0)
        with pytest.raises(PermissionError):
            await repo.delete_sync_connector(alice_b, c_agent.id)

        # 3. TEAM: owner, admin, alice, bob_ro, carol_rw read; bob_ro cannot mutate/delete
        for reader in (admin, owner, alice_a, bob_ro, carol_rw):
            assert await repo.get_sync_connector(reader, c_team.id) is not None
            curs, cnt = await repo.list_sync_cursors(reader, c_team.id)
            assert cnt == 1 and [c.id for c in curs] == ["cur_team"]
        assert await repo.get_sync_connector(outsider, c_team.id) is None
        assert await repo.get_sync_connector(other_tenant_admin, c_team.id) is None
        with pytest.raises(PermissionError):
            await repo.tombstone_sync_cursors(bob_ro, c_team.id, ["t1"])
        with pytest.raises(PermissionError):
            await repo.delete_sync_connector(bob_ro, c_team.id)
        # Anti-laundering: regular WRITE-ACL Carol is DENIED mutating/tombstoning/deleting c_team
        with pytest.raises(PermissionError):
            await repo.upsert_sync_cursor(
                carol_rw,
                _make_cursor(
                    cur_id="cur_team_carol",
                    connector_id=c_team.id,
                    subject_id="carol",
                    external_id="t2",
                ),
            )
        with pytest.raises(PermissionError):
            await repo.tombstone_sync_cursors(carol_rw, c_team.id, ["t1"])
        with pytest.raises(PermissionError):
            await repo.delete_sync_connector(carol_rw, c_team.id)
        # Space owner CAN upsert cursors on TEAM connector
        c_owner_cur = await repo.upsert_sync_cursor(
            owner,
            _make_cursor(
                cur_id="cur_team_owner",
                connector_id=c_team.id,
                subject_id="lead",
                external_id="t2",
            ),
        )
        assert c_owner_cur.status == SyncCursorStatus.ACTIVE

        # 4. RESTRICTED: literal prefix match (inc_1 != incX1)
        assert await repo.get_sync_connector(bob_ro, c_rest_ok.id) is not None
        assert await repo.get_sync_connector(bob_ro, c_rest_trap.id) is None
        assert await repo.get_sync_connector(owner, c_rest_ok.id) is None
        assert await repo.get_sync_connector(admin, c_rest_ok.id) is not None
        assert await repo.get_sync_connector(admin, c_rest_trap.id) is not None
        with pytest.raises(PermissionError):
            await repo.delete_sync_connector(bob_ro, c_rest_ok.id)

        # 5. list_sync_connectors exact authorized sets
        def _ids(res: tuple[list[SyncConnectorRecord], int]) -> set[str]:
            items, cnt = res
            assert len(items) == cnt
            return {c.id for c in items}

        assert _ids(await repo.list_sync_connectors(alice_a, "team:sec")) == {
            "c_priv",
            "c_agent",
            "c_team",
            "c_rest_ok",
        }
        assert _ids(await repo.list_sync_connectors(alice_b, "team:sec")) == {
            "c_priv",
            "c_team",
            "c_rest_ok",
        }
        assert _ids(await repo.list_sync_connectors(bob_ro, "team:sec")) == {"c_team", "c_rest_ok"}
        assert _ids(await repo.list_sync_connectors(owner, "team:sec")) == {"c_team"}
        assert _ids(await repo.list_sync_connectors(admin, "team:sec")) == {
            "c_team",
            "c_rest_ok",
            "c_rest_trap",
        }
        assert _ids(await repo.list_sync_connectors(outsider, "team:sec")) == set()
        assert _ids(await repo.list_sync_connectors(other_tenant_admin, "team:sec")) == set()

        # 6. Cross-tenant / missing connector behavior
        with pytest.raises(InvalidInputError):
            await repo.upsert_sync_cursor(
                other_tenant_admin,
                _make_cursor(
                    cur_id="cur_xt",
                    connector_id=c_team.id,
                    tenant_id="t2",
                    space_id="team:sec",
                    subject_id="boss",
                ),
            )
        assert await repo.tombstone_sync_cursors(other_tenant_admin, c_team.id, ["t1"]) == []
        assert await repo.delete_sync_connector(other_tenant_admin, c_team.id) is False
    finally:
        await repo.close()


async def test_sqlite_list_active_memories_by_source_acl_and_bitemporal(tmp_path: Path) -> None:
    """Verify list_active_memories_by_source enforces active valid_to IS NULL & 4-tier SQL ACL."""
    repo = SqliteRepository(str(tmp_path / "src_mems.db"), embedding_dim=16)
    await repo.init_schema()
    try:
        admin = RequestContext(tenant_id="t1", user_id="boss", agent_id="ag_boss", roles=["admin"])
        alice_a = RequestContext(
            tenant_id="t1", user_id="alice", agent_id="ag_a", roles=["member"]
        )
        alice_b = RequestContext(
            tenant_id="t1", user_id="alice", agent_id="ag_b", roles=["member"]
        )
        bob = RequestContext(tenant_id="t1", user_id="bob", agent_id="ag_bob", roles=["member"])
        other_tenant = RequestContext(
            tenant_id="t2", user_id="boss", agent_id="ag_boss", roles=["admin"]
        )

        await repo.ensure_space(
            admin,
            SpaceRecord(id="team:src", tenant_id="t1", kind=SpaceKind.TEAM, owner_id="boss"),
        )
        await repo.ensure_space(
            admin,
            SpaceRecord(id="team:other", tenant_id="t1", kind=SpaceKind.TEAM, owner_id="boss"),
        )
        await repo.grant_acl(
            admin,
            AclEntry(
                id="acl_src_bob_r",
                tenant_id="t1",
                space_id="team:src",
                resource_uri_prefix="mem://team/src/inc_1/",
                principal_id="bob",
                permission=AclPermission.READ,
            ),
        )

        t0 = datetime(2026, 12, 6, 8, 0, tzinfo=UTC)
        src1 = MemorySource(
            id="src_target",
            tenant_id="t1",
            space_id="team:src",
            subject_id="alice",
            content="Source 1",
            content_hash="h_src_1",
            operation_id="op_1",
        )
        src2 = MemorySource(
            id="src_other",
            tenant_id="t1",
            space_id="team:src",
            subject_id="alice",
            content="Source 2",
            content_hash="h_src_2",
            operation_id="op_2",
        )
        await repo.save_source(alice_a, src1)
        await repo.save_source(alice_a, src2)

        items = [
            MemoryItem(
                id="m_priv",
                tenant_id="t1",
                space_id="team:src",
                user_id="alice",
                agent_id="ag_a",
                visibility=Visibility.PRIVATE,
                uri_path="mem://private/alice/1.md",
                fact_type=FactType.WORLD,
                text="私有事实",
                content_hash="h1",
                recorded_at=t0,
                source_ids=["src_target"],
            ),
            MemoryItem(
                id="m_agent",
                tenant_id="t1",
                space_id="team:src",
                user_id="alice",
                agent_id="ag_a",
                visibility=Visibility.AGENT,
                uri_path="mem://agent/ag_a/1.md",
                text="代理事实",
                content_hash="h2",
                recorded_at=t0 + timedelta(seconds=1),
                source_ids=["src_target"],
            ),
            MemoryItem(
                id="m_team",
                tenant_id="t1",
                space_id="team:src",
                user_id="alice",
                agent_id="ag_a",
                visibility=Visibility.TEAM,
                uri_path="mem://team/src/1.md",
                text="团队事实",
                content_hash="h3",
                recorded_at=t0 + timedelta(seconds=2),
                source_ids=["src_target"],
            ),
            MemoryItem(
                id="m_rest_ok",
                tenant_id="t1",
                space_id="team:src",
                user_id="boss",
                agent_id="ag_boss",
                visibility=Visibility.RESTRICTED,
                uri_path="mem://team/src/inc_1/1.md",
                text="受限事实匹配",
                content_hash="h4",
                recorded_at=t0 + timedelta(seconds=3),
                source_ids=["src_target"],
            ),
            MemoryItem(
                id="m_rest_trap",
                tenant_id="t1",
                space_id="team:src",
                user_id="boss",
                agent_id="ag_boss",
                visibility=Visibility.RESTRICTED,
                uri_path="mem://team/src/incX1/1.md",
                text="受限事实陷阱",
                content_hash="h5",
                recorded_at=t0 + timedelta(seconds=4),
                source_ids=["src_target"],
            ),
            MemoryItem(
                id="m_bounded",
                tenant_id="t1",
                space_id="team:src",
                user_id="alice",
                agent_id="ag_a",
                visibility=Visibility.TEAM,
                uri_path="mem://team/src/bounded.md",
                text="临时有截止时间事实",
                content_hash="h6",
                valid_from=t0,
                valid_to=t0 + timedelta(days=1),
                recorded_at=t0 + timedelta(seconds=5),
                source_ids=["src_target"],
            ),
            MemoryItem(
                id="m_other_src",
                tenant_id="t1",
                space_id="team:src",
                user_id="alice",
                agent_id="ag_a",
                visibility=Visibility.TEAM,
                uri_path="mem://team/src/other_src.md",
                text="其他源事实",
                content_hash="h7",
                recorded_at=t0 + timedelta(seconds=6),
                source_ids=["src_other"],
            ),
            MemoryItem(
                id="m_other_space",
                tenant_id="t1",
                space_id="team:other",
                user_id="boss",
                agent_id="ag_boss",
                visibility=Visibility.TEAM,
                uri_path="mem://team/other/1.md",
                text="其他空间事实",
                content_hash="h8",
                recorded_at=t0 + timedelta(seconds=7),
                source_ids=["src_target"],
            ),
            MemoryItem(
                id="m_to_invalidate",
                tenant_id="t1",
                space_id="team:src",
                user_id="alice",
                agent_id="ag_a",
                visibility=Visibility.TEAM,
                uri_path="mem://team/src/inv.md",
                text="即将失效事实",
                content_hash="h9",
                recorded_at=t0 + timedelta(seconds=8),
                source_ids=["src_target"],
            ),
        ]
        for it in items:
            actor = admin if it.user_id == "boss" else alice_a
            await repo.upsert_memory(actor, it, deterministic_embed(it.text, 16))
        await repo.invalidate_memory(admin, "m_to_invalidate", t0 + timedelta(hours=1), "retracted")

        assert await repo.list_active_memories_by_source(admin, "team:src", "") == []
        assert (
            await repo.list_active_memories_by_source(other_tenant, "team:src", "src_target")
            == []
        )

        admin_mems = await repo.list_active_memories_by_source(admin, "team:src", "src_target")
        assert [m.id for m in admin_mems] == ["m_team", "m_rest_ok", "m_rest_trap"]
        assert all("src_target" in m.source_ids for m in admin_mems)

        bob_mems = await repo.list_active_memories_by_source(bob, "team:src", "src_target")
        assert [m.id for m in bob_mems] == ["m_team", "m_rest_ok"]

        alice_a_mems = await repo.list_active_memories_by_source(alice_a, "team:src", "src_target")
        assert [m.id for m in alice_a_mems] == ["m_priv", "m_agent"]

        alice_b_mems = await repo.list_active_memories_by_source(alice_b, "team:src", "src_target")
        assert [m.id for m in alice_b_mems] == ["m_priv"]
    finally:
        await repo.close()


async def test_sqlite_25_table_rtbf_zero_residue_erasure(tmp_path: Path) -> None:
    """Verify 25-table preview, cascade_erase_subject & post-scan zero residue for connectors."""
    repo = SqliteRepository(str(tmp_path / "rtbf25.db"), embedding_dim=16)
    await repo.init_schema()
    try:
        admin = RequestContext(
            tenant_id="t_er", user_id="boss", agent_id="ag_boss", roles=["admin"]
        )
        alice = RequestContext(
            tenant_id="t_er", user_id="alice", agent_id="ag_alice", roles=["member"]
        )
        bob = RequestContext(tenant_id="t_er", user_id="bob", agent_id="ag_bob", roles=["member"])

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
                    id=f"acl_er_{uid}",
                    tenant_id="t_er",
                    space_id="team:ops",
                    resource_uri_prefix="mem://",
                    principal_id=uid,
                    permission=AclPermission.WRITE,
                ),
            )

        c_alice_team = await repo.upsert_sync_connector(
            alice,
            _make_connector(
                conn_id="conn_alice_team",
                tenant_id="t_er",
                space_id="team:ops",
                subject_id="alice",
                agent_id="ag_alice",
                name="alice-team-priv",
                visibility=Visibility.PRIVATE,
            ),
        )
        c_alice_pers = await repo.upsert_sync_connector(
            alice,
            _make_connector(
                conn_id="conn_alice_pers",
                tenant_id="t_er",
                space_id="personal:alice",
                subject_id="alice",
                agent_id="ag_alice",
                name="alice-pers",
                visibility=Visibility.PRIVATE,
            ),
        )
        c_bob_team = await repo.upsert_sync_connector(
            bob,
            _make_connector(
                conn_id="conn_bob_team",
                tenant_id="t_er",
                space_id="team:ops",
                subject_id="bob",
                agent_id="ag_bob",
                name="bob-team-priv",
                visibility=Visibility.PRIVATE,
            ),
        )
        await repo.upsert_sync_cursor(
            alice,
            _make_cursor(
                cur_id="cur_at_1",
                connector_id=c_alice_team.id,
                tenant_id="t_er",
                space_id="team:ops",
                subject_id="alice",
                external_id="f1",
            ),
        )
        await repo.upsert_sync_cursor(
            alice,
            _make_cursor(
                cur_id="cur_at_2",
                connector_id=c_alice_team.id,
                tenant_id="t_er",
                space_id="team:ops",
                subject_id="alice",
                external_id="f2",
            ),
        )
        await repo.upsert_sync_cursor(
            alice,
            _make_cursor(
                cur_id="cur_ap_1",
                connector_id=c_alice_pers.id,
                tenant_id="t_er",
                space_id="personal:alice",
                subject_id="alice",
                external_id="p1",
            ),
        )
        await repo.upsert_sync_cursor(
            bob,
            _make_cursor(
                cur_id="cur_bt_1",
                connector_id=c_bob_team.id,
                tenant_id="t_er",
                space_id="team:ops",
                subject_id="bob",
                external_id="b1",
            ),
        )

        # Admin global erasure excludes personal:alice!
        admin_prev = await repo.preview_subject_erasure(admin, None, "alice")
        assert admin_prev["sync_connectors"] == 1
        assert admin_prev["sync_cursors"] == 2

        admin_erased = await repo.cascade_erase_subject(admin, None, "alice")
        assert admin_erased["sync_connectors"] == 1
        assert admin_erased["sync_cursors"] == 2

        admin_res = await repo.verify_subject_erasure_residue(admin, None, "alice")
        assert len(admin_res) == 25
        assert admin_res["sync_connectors"] == 0 and admin_res["sync_cursors"] == 0
        assert sum(admin_res.values()) == 0

        # Alice's personal connector & cursor survive intact
        pers_conn = await repo.get_sync_connector(alice, c_alice_pers.id)
        assert pers_conn is not None and pers_conn.cursor_count == 1

        # Alice erases personal:alice -> 0 residue everywhere for Alice, Bob stays intact
        pers_prev = await repo.preview_subject_erasure(alice, "personal:alice", "alice")
        assert pers_prev["sync_connectors"] == 1 and pers_prev["sync_cursors"] == 1
        pers_erased = await repo.cascade_erase_subject(alice, "personal:alice", "alice")
        assert pers_erased["sync_connectors"] == 1 and pers_erased["sync_cursors"] == 1
        pers_res = await repo.verify_subject_erasure_residue(alice, "personal:alice", "alice")
        assert len(pers_res) == 25 and sum(pers_res.values()) == 0

        assert repo._conn is not None
        for tbl in ("sync_cursors", "sync_connectors"):
            cnt = repo._conn.execute(
                f"SELECT COUNT(*) FROM {tbl} WHERE tenant_id = 't_er' AND subject_id = 'alice'"
            ).fetchone()[0]
            assert cnt == 0
        bob_conn = await repo.get_sync_connector(bob, c_bob_team.id)
        assert bob_conn is not None and bob_conn.cursor_count == 1
    finally:
        await repo.close()


async def test_postgres_connector_cursor_and_source_memory_methods_rls_and_placeholders_mock() -> (
    None
):
    """Verify all 8 PostgresRepository methods bind RLS first & balance %s placeholders."""
    pool = _PgFakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    owner = RequestContext(tenant_id="t_pg", user_id="lead", agent_id="ag_lead", roles=["member"])
    member_w = RequestContext(
        tenant_id="t_pg", user_id="carol", agent_id="ag_carol", roles=["member"]
    )
    conn_rec = _make_connector(
        conn_id="conn_pg_1",
        tenant_id="t_pg",
        space_id="team:eng",
        subject_id="lead",
        agent_id="ag_lead",
        kind=ConnectorKind.GIT,
        name="backend-repo",
        visibility=Visibility.TEAM,
        uri_path="mem://team/eng/connectors/git/",
        credential_ref="env:GIT_SYNC_TOKEN",
        config={"max_commits": 30},
    )
    conn_row = _connector_to_pg_row(conn_rec, cursor_count=2)
    cur_rec = _make_cursor(
        cur_id="cur_pg_1",
        connector_id="conn_pg_1",
        tenant_id="t_pg",
        space_id="team:eng",
        subject_id="lead",
        external_id="commit:abc123",
        metadata={"branch": "main"},
    )
    cur_row = _cursor_to_pg_row(cur_rec)

    # 1a. upsert_sync_connector (anti-laundering rejects member_w even with has_write_acl=True)
    pool.fetchone_queue.append({"kind": "team", "owner_id": "lead", "has_write_acl": True})
    with pytest.raises(PermissionError):
        await repo.upsert_sync_connector(
            member_w,
            conn_rec.model_copy(update={"subject_id": "carol", "agent_id": "ag_carol"}),
        )
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg",))
    _assert_pg_placeholders_balanced(pool)

    # 1b. upsert_sync_connector (insert branch)
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "lead", "has_write_acl": False},
            None,
            conn_row,
        ]
    )
    created = await repo.upsert_sync_connector(owner, conn_rec)
    assert created.id == "conn_pg_1" and created.cursor_count == 2
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg",))
    ins_sql, ins_params = pool.executed[3]
    assert "INSERT INTO sync_connectors" in ins_sql
    assert isinstance(ins_params[10], Jsonb)
    _assert_pg_placeholders_balanced(pool)

    # 1c. upsert_sync_connector (update branch)
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "lead", "has_write_acl": False},
            {
                "id": "conn_pg_1",
                "subject_id": "lead",
                "agent_id": "ag_lead",
                "visibility": "team",
                "uri_path": "mem://team/eng/connectors/git/",
            },
            conn_row,
        ]
    )
    updated = await repo.upsert_sync_connector(owner, conn_rec)
    assert updated.id == "conn_pg_1"
    assert "FOR UPDATE" in pool.executed[2][0]
    upd_sql, upd_params = pool.executed[3]
    assert "UPDATE sync_connectors" in upd_sql
    assert isinstance(upd_params[5], Jsonb)
    _assert_pg_placeholders_balanced(pool)

    # 1d. upsert_sync_connector RLS InsufficientPrivilege -> PermissionError & UniqueViolation
    for exc_cls, expected_cls in (
        (psycopg.errors.InsufficientPrivilege, PermissionError),
        (psycopg.errors.UniqueViolation, ConflictError),
    ):

        def _raise_on_conn_insert(sql: str, _params: Any, _cls: Any = exc_cls) -> None:
            if "INSERT INTO sync_connectors" in sql:
                raise _cls("pg error")

        pool.fetchone_queue.extend(
            [{"kind": "team", "owner_id": "lead", "has_write_acl": False}, None]
        )
        pool.on_execute = _raise_on_conn_insert
        try:
            with pytest.raises(expected_cls):
                await repo.upsert_sync_connector(owner, conn_rec)
        finally:
            pool.on_execute = None

    # 2. get_sync_connector
    pool.executed.clear()
    pool.fetchone_queue.append(conn_row)
    got = await repo.get_sync_connector(owner, "conn_pg_1")
    assert got is not None and got.cursor_count == 2
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg",))
    assert "FROM sync_connectors sc" in pool.executed[1][0]
    assert "sc.visibility = 'private'" in pool.executed[1][0]
    _assert_pg_placeholders_balanced(pool)

    # 3. list_sync_connectors
    pool.executed.clear()
    pool.fetchone_queue.append({"total": 1})
    pool.fetchall_queue.append([conn_row])
    conns, total = await repo.list_sync_connectors(
        owner, "team:eng", kind=ConnectorKind.GIT, limit=10, offset=2
    )
    assert total == 1 and [c.id for c in conns] == ["conn_pg_1"]
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg",))
    assert "sc.kind = %s" in pool.executed[1][0]
    assert "LIMIT %s OFFSET %s" in pool.executed[2][0]
    _assert_pg_placeholders_balanced(pool)

    # 4. delete_sync_connector (deletes sync_cursors BEFORE sync_connectors!)
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {"id": "conn_pg_1", "space_id": "team:eng", "visibility": "team"},
            {"kind": "team", "owner_id": "lead"},
            {"?column?": 1},
        ]
    )
    pool.next_rowcount = 1
    assert await repo.delete_sync_connector(owner, "conn_pg_1") is True
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg",))
    assert "FOR UPDATE" in pool.executed[1][0]
    del_sqls = [sql for sql, _ in pool.executed if "DELETE FROM" in sql]
    assert len(del_sqls) == 2
    assert "DELETE FROM sync_cursors" in del_sqls[0]
    assert "DELETE FROM sync_connectors" in del_sqls[1]
    _assert_pg_placeholders_balanced(pool)

    # 5a. upsert_sync_cursor (insert branch + missing/wrong-space InvalidInputError)
    pool.executed.clear()
    pool.fetchone_queue.append(None)
    with pytest.raises(InvalidInputError):
        await repo.upsert_sync_cursor(owner, cur_rec)
    _assert_pg_placeholders_balanced(pool)

    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {
                "id": "conn_pg_1",
                "space_id": "team:eng",
                "subject_id": "lead",
                "agent_id": "ag_lead",
                "visibility": "team",
                "uri_path": "mem://team/eng/git/",
            },
            {"kind": "team", "owner_id": "lead"},
            {"?column?": 1},
            None,
            cur_row,
        ]
    )
    saved_cur = await repo.upsert_sync_cursor(owner, cur_rec)
    assert saved_cur.id == "cur_pg_1" and saved_cur.metadata == {"branch": "main"}
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg",))
    cur_ins_sql, cur_ins_params = pool.executed[5]
    assert "INSERT INTO sync_cursors" in cur_ins_sql
    assert isinstance(cur_ins_params[13], Jsonb)
    assert "UPDATE sync_connectors" in pool.executed[6][0]
    _assert_pg_placeholders_balanced(pool)

    # 5b. upsert_sync_cursor (update existing cursor branch resets status='active', tombstoned_at)
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {
                "id": "conn_pg_1",
                "space_id": "team:eng",
                "subject_id": "lead",
                "agent_id": "ag_lead",
                "visibility": "team",
                "uri_path": "mem://team/eng/git/",
            },
            {"kind": "team", "owner_id": "lead"},
            {"?column?": 1},
            {"id": "cur_pg_1"},
            cur_row,
        ]
    )
    upd_cur = await repo.upsert_sync_cursor(owner, cur_rec)
    assert upd_cur.id == "cur_pg_1"
    cur_upd_sql, cur_upd_params = pool.executed[5]
    assert "UPDATE sync_cursors" in cur_upd_sql
    assert "status = 'active'" in cur_upd_sql
    assert "tombstoned_at = NULL" in cur_upd_sql
    assert isinstance(cur_upd_params[9], Jsonb)
    _assert_pg_placeholders_balanced(pool)

    # 6. list_sync_cursors
    pool.executed.clear()
    pool.fetchone_queue.extend([{"?column?": 1}, {"total": 1}])
    pool.fetchall_queue.append([cur_row])
    curs, cur_total = await repo.list_sync_cursors(
        owner, "conn_pg_1", status=SyncCursorStatus.ACTIVE, limit=50, offset=0
    )
    assert cur_total == 1 and [c.id for c in curs] == ["cur_pg_1"]
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg",))
    assert "c.status = %s" in pool.executed[2][0]
    assert "ORDER BY c.last_synced_at DESC, c.id DESC" in pool.executed[3][0]
    _assert_pg_placeholders_balanced(pool)

    # 7. tombstone_sync_cursors
    pool.executed.clear()
    tomb_row = dict(
        cur_row,
        status="tombstoned",
        tombstoned_at=datetime(2026, 12, 6, 11, 0, tzinfo=UTC),
    )
    pool.fetchone_queue.extend(
        [
            {"id": "conn_pg_1", "space_id": "team:eng", "visibility": "team"},
            {"kind": "team", "owner_id": "lead"},
            {"?column?": 1},
        ]
    )
    pool.fetchall_queue.append([tomb_row])
    tombstoned = await repo.tombstone_sync_cursors(owner, "conn_pg_1", ["commit:abc123"])
    assert len(tombstoned) == 1 and tombstoned[0].status == SyncCursorStatus.TOMBSTONED
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg",))
    assert "external_id = ANY(%s)" in pool.executed[4][0]
    assert "RETURNING *" in pool.executed[4][0]
    assert "UPDATE sync_connectors" in pool.executed[5][0]
    _assert_pg_placeholders_balanced(pool)

    # 8. list_active_memories_by_source
    pool.executed.clear()
    mem = MemoryItem(
        id="mem_pg_src_1",
        tenant_id="t_pg",
        space_id="team:eng",
        user_id="lead",
        agent_id="ag_lead",
        visibility=Visibility.TEAM,
        uri_path="mem://team/eng/doc.md",
        text="PG 源关联活跃记忆",
        content_hash="h_pg_1",
        source_ids=["src_pg_1"],
    )
    pool.fetchall_queue.extend(
        [
            [_memory_to_pg_row(mem)],
            [{"memory_id": "mem_pg_src_1", "source_id": "src_pg_1"}],
        ]
    )
    src_mems = await repo.list_active_memories_by_source(owner, "team:eng", "src_pg_1")
    assert [m.id for m in src_mems] == ["mem_pg_src_1"]
    assert src_mems[0].source_ids == ["src_pg_1"]
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg",))
    assert "m.status = 'active' AND m.valid_to IS NULL" in pool.executed[1][0]
    assert "FROM memory_provenance p" in pool.executed[1][0]
    assert "m.visibility = 'private'" in pool.executed[1][0]
    _assert_pg_placeholders_balanced(pool)

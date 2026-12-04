"""Tests for PostgresRepository: migration DDL, FORCE RLS, Compose, unit & live contract."""

from __future__ import annotations

import inspect
import json
import os
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from pgvector import Vector
from psycopg.adapt import PyFormat, Transformer
from psycopg.types.json import Jsonb

from memohub.exceptions import ConflictError, EmbeddingDimensionError
from memohub.models import (
    AclEntry,
    AclPermission,
    ExtractStatus,
    FactType,
    MemoryItem,
    MemorySlot,
    MemorySource,
    RecallFilters,
    RequestContext,
    SlotSchemaSpec,
    SlotValueType,
    SpaceKind,
    SpaceRecord,
    UserProfile,
    Visibility,
)
from memohub.storage.base import StorageRepository
from memohub.storage.postgres_repo import PostgresRepository, render_postgres_migration_sql
from memohub.storage.tokenizer import build_pg_tsquery
from tests.storage_contract import run_storage_contract_suite

_REPO_ROOT = Path(__file__).resolve().parent.parent
_COMPOSE_PATH = _REPO_ROOT / "docker-compose.yml"

_TENANT_TABLES = (
    "spaces",
    "memory_sources",
    "memory_items",
    "user_profiles",
    "memory_provenance",
    "memory_revisions",
    "memory_acl",
    "memory_slots",
    "review_queue",
)


class _FakeCursor:
    def __init__(self, pool: _FakePool) -> None:
        self._pool = pool

    async def execute(self, sql: str, params: Any = None) -> _FakeCursor:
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


class _FakeConn:
    def __init__(self, pool: _FakePool) -> None:
        self._pool = pool

    @asynccontextmanager
    async def transaction(self):
        self._pool.tx_events.append("begin")
        try:
            yield self
            self._pool.tx_events.append("commit")
        except Exception:
            self._pool.tx_events.append("rollback")
            raise

    @asynccontextmanager
    async def cursor(self, **_kwargs: Any):
        yield _FakeCursor(self._pool)


class _FakePool:
    def __init__(self) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.tx_events: list[str] = []
        self.fetchone_queue: list[dict[str, Any] | None] = []
        self.fetchall_queue: list[list[dict[str, Any]]] = []
        self.next_rowcount: int = 1
        self.on_execute: Any = None

    @asynccontextmanager
    async def connection(self):
        yield _FakeConn(self)


def _fake_item_row(item: MemoryItem) -> dict[str, Any]:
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
        "fts_tokens": item.fts_tokens or "深色 主题",
        "attrs_json": item.attrs,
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


def _fake_source_row(src: MemorySource) -> dict[str, Any]:
    return {
        "id": src.id,
        "tenant_id": src.tenant_id,
        "space_id": src.space_id,
        "subject_id": src.subject_id,
        "agent_id": src.agent_id,
        "kind": src.kind,
        "external_ref": src.external_ref,
        "content": src.content,
        "content_hash": src.content_hash,
        "pii_redacted": src.pii_redacted,
        "matched_guard_rules_json": src.matched_guard_rules,
        "trust_level": src.trust_level,
        "visibility": src.visibility.value,
        "uri_hint": src.uri_hint,
        "occurred_at": src.occurred_at,
        "operation_id": src.operation_id,
        "extract_status": src.extract_status.value,
        "metadata_json": src.metadata,
        "created_at": src.created_at,
        "deleted_at": src.deleted_at,
    }


def _fake_slot_row(slot: MemorySlot) -> dict[str, Any]:
    return {
        "id": slot.id,
        "tenant_id": slot.tenant_id,
        "space_id": slot.space_id,
        "subject_id": slot.subject_id,
        "agent_id": slot.agent_id,
        "slot_key": slot.slot_key,
        "value_json": slot.value,
        "value_type": slot.value_type.value,
        "schema_spec_json": (
            slot.schema_spec.model_dump(mode="json") if slot.schema_spec is not None else None
        ),
        "visibility": slot.visibility.value,
        "uri_path": slot.uri_path,
        "source_id": slot.source_id,
        "valid_from": slot.valid_from,
        "valid_to": slot.valid_to,
        "recorded_at": slot.recorded_at,
        "expired_at": slot.expired_at,
        "status": slot.status.value,
        "version": slot.version,
        "updated_by": slot.updated_by,
    }


def test_postgres_migration_sql_has_parity_tables_rls_and_indexes() -> None:
    ddl = render_postgres_migration_sql(1024)

    assert "CREATE EXTENSION IF NOT EXISTS vector" in ddl
    assert "vector(1024)" in ddl
    assert "USING hnsw" in ddl
    assert "vector_cosine_ops" in ddl
    assert "to_tsvector('simple', fts_tokens)" in ddl
    assert "USING gin" in ddl
    assert "PRIMARY KEY (tenant_id, id)" in ddl
    assert "uq_sources_dedup" in ddl
    assert "DROP INDEX IF EXISTS uq_sources_dedup" in ddl
    assert "WHERE external_ref IS NULL AND deleted_at IS NULL" in ddl
    assert "WHERE deleted_at IS NULL" in ddl

    for table in _TENANT_TABLES:
        assert re.search(rf"CREATE TABLE IF NOT EXISTS {table}\b", ddl), table
        assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in ddl
        assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in ddl
        assert f"CREATE POLICY {table}_tenant_isolation ON {table}" in ddl
        assert ddl.count("current_setting('app.tenant_id', true)") >= len(_TENANT_TABLES)

    with pytest.raises(ValueError):
        render_postgres_migration_sql(0)
    with pytest.raises(ValueError):
        render_postgres_migration_sql(-4)
    with pytest.raises(ValueError):
        render_postgres_migration_sql(True)


def test_docker_compose_uses_named_volume_and_no_host_bind_mount() -> None:
    content = _COMPOSE_PATH.read_text(encoding="utf-8")
    assert "pgvector/pgvector:pg16" in content
    assert "memohub_pgdata:/var/lib/postgresql/data" in content
    assert "127.0.0.1:${MEMOHUB_PG_PORT:-5432}:5432" in content
    expected_api_key_line = (
        "MEMOHUB_API_KEY: ${MEMOHUB_API_KEY:?"
        "Set MEMOHUB_API_KEY in .env before starting team Compose stack}"
    )
    assert expected_api_key_line in content
    assert "pg_isready" in content
    assert re.search(r"(?m)^volumes:\s*\n\s+memohub_pgdata:", content)
    assert "./data:" not in content
    assert not re.search(r"(?m)^\s*-\s*['\"]?(?:\.{1,2}[/\\]|[/\\]|[A-Za-z]:[/\\])", content)


async def test_postgres_repository_sets_rls_tenant_context_and_validates_dim() -> None:
    # All 35 abstract methods of StorageRepository must be concrete on PostgresRepository
    abstract_methods = {
        name
        for name, val in inspect.getmembers(StorageRepository)
        if getattr(val, "__isabstractmethod__", False)
    }
    assert len(abstract_methods) == 35
    for method_name in abstract_methods:
        impl = getattr(PostgresRepository, method_name)
        assert impl is not getattr(StorageRepository, method_name)

    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    ctx = RequestContext(
        tenant_id="tenant_rls", user_id="alice", agent_id="claude", roles=["owner"]
    )

    # (a) get_profile sets app.tenant_id FIRST inside the transaction
    pool.fetchone_queue.append(
        {
            "id": "prof_1",
            "tenant_id": "tenant_rls",
            "space_id": "personal:alice",
            "subject_id": "alice",
            "static_facts_json": ["喜欢深色主题"],
            "dynamic_context_json": ["实现 PostgresRepository"],
            "rendered_md": "# Profile",
            "updated_at": datetime(2026, 11, 26, 12, 0, tzinfo=UTC),
        }
    )
    prof = await repo.get_profile(ctx, "personal:alice", "alice")
    assert isinstance(prof, UserProfile)
    assert prof.static_facts == ["喜欢深色主题"]
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("tenant_rls",))
    assert "FROM user_profiles" in pool.executed[1][0]
    assert pool.tx_events == ["begin", "commit"]

    # (b) hybrid_search and upsert_memory raise EmbeddingDimensionError on wrong dim
    with pytest.raises(EmbeddingDimensionError):
        await repo.hybrid_search(ctx, "personal:alice", "深色主题", [0.1, 0.2], top_k=5)

    bad_item = MemoryItem(
        id="mem_bad_dim",
        tenant_id="tenant_rls",
        space_id="personal:alice",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path="mem://personal/alice/memories/test.md",
        fact_type=FactType.PREFERENCE,
        text="测试向量维度校验",
        content_hash="h_bad",
    )
    with pytest.raises(EmbeddingDimensionError):
        await repo.upsert_memory(ctx, bad_item, [0.1, 0.2])

    # (c) cascade_erase_subject rejects non-admin attempting to erase another user,
    #     and rejects even admin when targeting personal:* or custom SpaceKind.PERSONAL space
    mallory = RequestContext(
        tenant_id="tenant_rls", user_id="mallory", agent_id="claude", roles=["member"]
    )
    with pytest.raises(PermissionError):
        await repo.cascade_erase_subject(mallory, "personal:alice", "alice")
    boss_admin = RequestContext(
        tenant_id="tenant_rls", user_id="boss", agent_id="claude", roles=["admin"]
    )
    with pytest.raises(PermissionError):
        await repo.cascade_erase_subject(boss_admin, "personal:alice", "alice")
    pool.fetchone_queue.append({"kind": "personal", "owner_id": "alice"})
    with pytest.raises(PermissionError):
        await repo.cascade_erase_subject(boss_admin, "custom_diary", "alice")

    # Admin global erasure (space_id=None) excludes personal:* and spaces.kind = 'personal' in SQL
    pool.executed.clear()
    pool.next_rowcount = 1
    await repo.cascade_erase_subject(boss_admin, None, "alice")
    delete_sqls = [sql for sql, _ in pool.executed if "DELETE FROM" in sql]
    assert len(delete_sqls) == 7
    assert any("DELETE FROM memory_slots" in sql for sql in delete_sqls)
    assert any("DELETE FROM review_queue" in sql for sql in delete_sqls)
    assert any(
        "DELETE FROM memory_revisions" in sql and "FROM memory_slots" in sql
        for sql in delete_sqls
    )
    for dsql in delete_sqls:
        assert "LEFT(" in dsql and "!= 'personal:'" in dsql
        assert "sp.kind = 'personal'" in dsql

    # (d) mark_sources_status preserves RLS using tracked source tenant, rejects unknown without tid
    pool.executed.clear()
    src = MemorySource(
        id="src_rls_1",
        tenant_id="tenant_rls",
        space_id="personal:alice",
        subject_id="alice",
        content="偏好使用 uv",
        content_hash="h_src_1",
        operation_id="op_1",
    )
    pool.fetchone_queue.extend([None, _fake_source_row(src)])
    saved_src, created = await repo.save_source(ctx, src)
    assert created is True
    assert saved_src.id == "src_rls_1"

    pool.executed.clear()
    await repo.mark_sources_status(["src_rls_1"], ExtractStatus.DONE)
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("tenant_rls",))
    assert "UPDATE memory_sources" in pool.executed[1][0]

    with pytest.raises(ValueError):
        await repo.mark_sources_status(["untracked_source_id"], ExtractStatus.DONE)

    # claim_pending_sources uses FOR UPDATE SKIP LOCKED and remembers tenant for subsequent mark
    pool.executed.clear()
    src2 = src.model_copy(update={"id": "src_rls_2"})
    pool.fetchall_queue.append([_fake_source_row(src2)])
    claimed = await repo.claim_pending_sources("tenant_rls", "personal:alice", "alice", limit=5)
    assert [s.id for s in claimed] == ["src_rls_2"]
    assert claimed[0].extract_status == ExtractStatus.PROCESSING
    assert "FOR UPDATE SKIP LOCKED" in pool.executed[1][0]
    await repo.mark_sources_status(["src_rls_2"], ExtractStatus.DONE)

    # (e) hybrid_search runs jieba-tokenized to_tsquery('simple', ...) + cosine <=> + RRF
    pool.executed.clear()
    pool.fetchall_queue.extend([[], []])  # vec_rows, fts_rows
    hits = await repo.hybrid_search(
        ctx, "personal:alice", "深色主题", [1.0, 0.0, 0.0, 0.0], top_k=5
    )
    assert hits == []
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("tenant_rls",))
    assert "<=>" in pool.executed[1][0]
    assert isinstance(pool.executed[1][1][0], Vector)
    assert "to_tsquery('simple'" in pool.executed[2][0]
    assert "plainto_tsquery" not in pool.executed[2][0]
    assert "ts_rank_cd" in pool.executed[2][0]
    assert pool.executed[2][1][0] == "深色 | 主题"

    # Punctuation-only query skips FTS branch cleanly
    pool.executed.clear()
    pool.fetchall_queue.append([])
    await repo.hybrid_search(ctx, "personal:alice", "--- ??? !!!", [1.0, 0.0, 0.0, 0.0], top_k=5)
    assert len(pool.executed) == 2  # set_config + vec query only

    # (f) upsert_memory binds pgvector.Vector, populates fts_tokens, provenance, and revision;
    #     cross-tenant PK collision caught via InsufficientPrivilege -> PermissionError
    pool.executed.clear()
    item = MemoryItem(
        id="mem_ok_1",
        tenant_id="tenant_rls",
        space_id="personal:alice",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path="mem://personal/alice/memories/preferences/theme.md",
        fact_type=FactType.PREFERENCE,
        text="Alice 喜欢深色主题",
        content_hash="h_theme",
        source_ids=["src_rls_1"],
    )
    pool.fetchone_queue.extend([None, _fake_item_row(item)])
    pool.fetchall_queue.append([{"memory_id": "mem_ok_1", "source_id": "src_rls_1"}])
    stored = await repo.upsert_memory(ctx, item, [1.0, 0.0, 0.0, 0.0])
    assert stored.id == "mem_ok_1"
    assert stored.source_ids == ["src_rls_1"]
    insert_sql, insert_params = pool.executed[2]
    assert "INSERT INTO memory_items" in insert_sql
    assert isinstance(insert_params[13], Vector)
    assert "深色" in insert_params[12]

    def _raise_rls_collision(sql: str, _params: Any) -> None:
        if "INSERT INTO memory_items" in sql:
            raise psycopg.errors.InsufficientPrivilege("rls violation")

    pool.fetchone_queue.append(None)
    pool.on_execute = _raise_rls_collision
    try:
        with pytest.raises(PermissionError):
            await repo.upsert_memory(ctx, item, [1.0, 0.0, 0.0, 0.0])
    finally:
        pool.on_execute = None

    # (g) ensure_space, grant_acl, list_by_uri, cascade_erase_subject, and init_schema
    pool.executed.clear()
    space = SpaceRecord(
        id="team:eng", tenant_id="tenant_rls", kind=SpaceKind.TEAM, owner_id="alice"
    )
    pool.fetchone_queue.append(
        {
            "id": space.id,
            "tenant_id": space.tenant_id,
            "kind": space.kind.value,
            "owner_id": space.owner_id,
            "default_visibility": space.default_visibility.value,
            "config_json": {},
            "created_at": space.created_at,
        }
    )
    ensured = await repo.ensure_space(ctx, space)
    assert ensured.id == "team:eng"

    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "alice"},
            {
                "id": "acl_1",
                "tenant_id": "tenant_rls",
                "space_id": "team:eng",
                "resource_uri_prefix": "mem://team/eng/inc_1/",
                "principal_id": "bob",
                "role": "member",
                "permission": "read",
                "created_at": datetime.now(UTC),
            },
        ]
    )
    acl = await repo.grant_acl(
        ctx,
        AclEntry(
            id="acl_1",
            tenant_id="tenant_rls",
            space_id="team:eng",
            resource_uri_prefix="mem://team/eng/inc_1/",
            principal_id="bob",
            permission=AclPermission.READ,
        ),
    )
    assert acl.permission == AclPermission.READ

    pool.executed.clear()
    pool.fetchall_queue.append([])
    await repo.list_by_uri(ctx, "team:eng", "mem://team/eng/inc_1/")
    assert "LEFT(m.uri_path, LENGTH(%s)) = %s" in pool.executed[1][0]
    assert "LIKE" not in pool.executed[1][0]

    pool.executed.clear()
    pool.fetchone_queue.append({"kind": "personal", "owner_id": "alice"})
    pool.next_rowcount = 2
    counts = await repo.cascade_erase_subject(ctx, "personal:alice", "alice")
    assert counts == {
        "items": 2,
        "sources": 2,
        "profiles": 2,
        "provenance": 2,
        "revisions": 2,
        "slots": 2,
        "reviews": 2,
    }
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("tenant_rls",))

    pool.executed.clear()
    await repo.init_schema()
    assert any("CREATE EXTENSION IF NOT EXISTS vector" in sql for sql, _ in pool.executed)


async def test_postgres_save_source_pre_select_dedup_without_insert() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    ctx = RequestContext(
        tenant_id="tenant_rls", user_id="alice", agent_id="claude", roles=["owner"]
    )
    src = MemorySource(
        id="src_same_id",
        tenant_id="tenant_rls",
        space_id="personal:alice",
        subject_id="alice",
        content="重复提交同一 ID 的源消息",
        content_hash="hash_same",
        operation_id="op_same",
    )
    pool.fetchone_queue.append(_fake_source_row(src))

    saved, created = await repo.save_source(ctx, src)
    assert created is False
    assert saved.id == "src_same_id"
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("tenant_rls",))
    assert "SELECT * FROM memory_sources" in pool.executed[1][0]
    assert not any("INSERT INTO memory_sources" in sql for sql, _ in pool.executed)

    # Pre-SELECT hit also records source_id -> tenant_id for fallback mark_sources_status
    pool.executed.clear()
    await repo.mark_sources_status(["src_same_id"], ExtractStatus.DONE)
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("tenant_rls",))
    assert "UPDATE memory_sources" in pool.executed[1][0]

    # Concurrent distinct-ID race fallback: pre-SELECT misses, INSERT conflicts -> post-SELECT
    pool.executed.clear()
    src_race = src.model_copy(update={"id": "src_race_other"})
    pool.fetchone_queue.extend([None, None, _fake_source_row(src)])
    saved_race, created_race = await repo.save_source(ctx, src_race)
    assert created_race is False
    assert saved_race.id == "src_same_id"
    assert any("ON CONFLICT" in sql for sql, _ in pool.executed)


async def test_postgres_mark_sources_status_with_explicit_tenant_on_fresh_instance() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    assert repo._source_tenants == {}

    await repo.mark_sources_status(
        ["src_from_prior_process"], ExtractStatus.DONE, tenant_id="tenant_a"
    )
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("tenant_a",))
    assert "UPDATE memory_sources" in pool.executed[1][0]
    assert pool.executed[1][1] == ("done", "tenant_a", ["src_from_prior_process"])
    assert pool.tx_events == ["begin", "commit"]


def test_build_pg_tsquery_or_tokens_sanitization_and_cap() -> None:
    assert build_pg_tsquery("") == ""
    assert build_pg_tsquery("--- ??? !!! ___") == ""
    assert build_pg_tsquery("PostgreSQL 支持中文全文检索 & 'drop table'!") != ""
    q = build_pg_tsquery("深色主题 深色 & | ! ( ) ' : *")
    assert q == "深色 | 主题"
    many = " ".join(f"tok{i}" for i in range(40))
    parts = build_pg_tsquery(many).split(" | ")
    assert len(parts) == 32
    assert parts[0] == "tok0" and parts[-1] == "tok31"


async def test_postgres_profile_acl_and_can_write_space_sql_pushdown() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(tenant_id="t_acl", user_id="alice", agent_id="claude", roles=["member"])
    bob = RequestContext(tenant_id="t_acl", user_id="bob", agent_id="claude", roles=["member"])
    admin_ctx = RequestContext(
        tenant_id="t_acl", user_id="boss", agent_id="claude", roles=["admin"]
    )

    # get_profile pushes spaces + memory_acl check into SQL
    pool.fetchone_queue.append(None)
    assert await repo.get_profile(bob, "personal:alice", "alice") is None
    assert "LEFT JOIN spaces" in pool.executed[1][0]
    assert "memory_acl" in pool.executed[1][0]

    # save_profile rejects unauthorized personal profile write (even admin)
    pool.executed.clear()
    pool.fetchone_queue.append({"kind": "personal", "owner_id": "alice", "has_write_acl": False})
    with pytest.raises(PermissionError):
        await repo.save_profile(
            admin_ctx,
            UserProfile(
                tenant_id="t_acl",
                space_id="personal:alice",
                subject_id="alice",
                static_facts=["hijack"],
            ),
        )
    assert not any("INSERT INTO user_profiles" in sql for sql, _ in pool.executed)

    # save_profile rejects READ-only member writing someone else's profile in team space
    pool.executed.clear()
    pool.fetchone_queue.append({"kind": "team", "owner_id": "boss", "has_write_acl": False})
    with pytest.raises(PermissionError):
        await repo.save_profile(
            bob,
            UserProfile(
                tenant_id="t_acl",
                space_id="team:eng",
                subject_id="alice",
                static_facts=["hijack"],
            ),
        )

    # can_write_space enforces personal ownership & shared space write ACL via SQL
    pool.executed.clear()
    pool.fetchone_queue.append(None)
    assert await repo.can_write_space(bob, "personal:alice") is False
    pool.fetchone_queue.append(None)
    assert await repo.can_write_space(alice, "personal:alice") is True
    pool.fetchone_queue.append({"kind": "team", "owner_id": "boss", "has_write_acl": False})
    assert await repo.can_write_space(bob, "team:eng") is False
    pool.fetchone_queue.append({"kind": "team", "owner_id": "boss", "has_write_acl": True})
    assert await repo.can_write_space(bob, "team:eng") is True
    pool.fetchone_queue.append({"kind": "personal", "owner_id": "alice", "has_write_acl": True})
    assert await repo.can_write_space(admin_ctx, "personal:alice") is False


async def test_postgres_acl_management_and_init_schema_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(tenant_id="t_acl", user_id="alice", agent_id="claude", roles=["member"])
    bob = RequestContext(tenant_id="t_acl", user_id="bob", agent_id="claude", roles=["member"])
    admin_ctx = RequestContext(
        tenant_id="t_acl", user_id="boss", agent_id="claude", roles=["admin"]
    )

    # Non-owner member cannot grant_acl or list_acl on team space
    pool.fetchone_queue.append({"kind": "team", "owner_id": "alice"})
    with pytest.raises(PermissionError):
        await repo.grant_acl(
            bob,
            AclEntry(
                id="acl_bad",
                tenant_id="t_acl",
                space_id="team:eng",
                principal_id="bob",
                permission=AclPermission.WRITE,
            ),
        )
    assert not any("INSERT INTO memory_acl" in sql for sql, _ in pool.executed)

    pool.executed.clear()
    pool.fetchone_queue.append({"kind": "team", "owner_id": "alice"})
    with pytest.raises(PermissionError):
        await repo.list_acl(bob, "team:eng")
    assert not any("FROM memory_acl" in sql for sql, _ in pool.executed)

    # Space owner and admin CAN list_acl
    pool.executed.clear()
    pool.fetchone_queue.append({"kind": "team", "owner_id": "alice"})
    pool.fetchall_queue.append(
        [
            {
                "id": "acl_1",
                "tenant_id": "t_acl",
                "space_id": "team:eng",
                "resource_uri_prefix": "mem://team/eng/",
                "principal_id": "bob",
                "role": "member",
                "permission": "read",
                "created_at": datetime.now(UTC),
            }
        ]
    )
    entries = await repo.list_acl(alice, "team:eng")
    assert len(entries) == 1 and entries[0].principal_id == "bob"

    pool.fetchone_queue.append({"kind": "team", "owner_id": "alice"})
    pool.fetchall_queue.append([])
    assert await repo.list_acl(admin_ctx, "team:eng") == []

    # Concurrent init_schema() when self._pool is None acquires pool lock & runs bootstrap once
    bootstrap_calls = 0
    pool_open_calls = 0
    fresh_pool = _FakePool()

    class _FakeBootstrapConn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, sql: str) -> None:
            nonlocal bootstrap_calls
            bootstrap_calls += 1
            await asyncio.sleep(0.01)
            assert "CREATE EXTENSION IF NOT EXISTS vector" in sql

    async def fake_connect(*_args: Any, **_kwargs: Any) -> _FakeBootstrapConn:
        return _FakeBootstrapConn()

    class _FakeAsyncPool:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def open(self) -> None:
            nonlocal pool_open_calls
            pool_open_calls += 1

        @asynccontextmanager
        async def connection(self):
            async with fresh_pool.connection() as conn:
                yield conn

        async def close(self) -> None:
            return None

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", fake_connect)
    monkeypatch.setattr("memohub.storage.postgres_repo.AsyncConnectionPool", _FakeAsyncPool)

    fresh_repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
    )
    await asyncio.gather(fresh_repo.init_schema(), fresh_repo.init_schema())
    assert bootstrap_calls == 1
    assert pool_open_calls == 1
    assert fresh_repo._pool is not None
    await fresh_repo.close()


async def test_postgres_hybrid_search_pushes_recall_filters_to_sql() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    ctx = RequestContext(
        tenant_id="tenant_flt", user_id="alice", agent_id="claude", roles=["member"]
    )
    filters = RecallFilters(
        fact_types=[FactType.PREFERENCE, FactType.PROCEDURE],
        visibilities=[Visibility.PRIVATE, Visibility.TEAM],
        min_confidence=0.8,
        user_id="bob",
        agent_id="cursor",
    )

    pool.fetchall_queue.extend([[], []])
    hits = await repo.hybrid_search(
        ctx=ctx,
        space_id="team:eng",
        query="深色主题",
        query_embedding=[1.0, 0.0, 0.0, 0.0],
        top_k=5,
        filters=filters,
    )
    assert hits == []
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("tenant_flt",))
    vec_sql, vec_params = pool.executed[1]
    fts_sql, fts_params = pool.executed[2]

    for sql, params in ((vec_sql, vec_params), (fts_sql, fts_params)):
        assert "m.fact_type = ANY(%s)" in sql
        assert "m.visibility = ANY(%s)" in sql
        assert "m.confidence >= %s" in sql
        assert "(m.visibility = 'private' AND m.user_id = %s)" in sql
        assert sql.count("m.user_id = %s") == 2
        assert sql.count("m.agent_id = %s") == 2
        assert ["preference", "procedure"] in params
        assert ["private", "team"] in params
        assert 0.8 in params
        assert "bob" in params
        assert "cursor" in params

    # Explicit empty filter lists short-circuit after embedding dimension check without SQL
    pool.executed.clear()
    assert (
        await repo.hybrid_search(
            ctx,
            "team:eng",
            "深色主题",
            [1.0, 0.0, 0.0, 0.0],
            filters=RecallFilters(fact_types=[]),
        )
        == []
    )
    assert (
        await repo.hybrid_search(
            ctx,
            "team:eng",
            "深色主题",
            [1.0, 0.0, 0.0, 0.0],
            filters=RecallFilters(visibilities=[]),
        )
        == []
    )
    assert pool.executed == []

    with pytest.raises(EmbeddingDimensionError):
        await repo.hybrid_search(
            ctx,
            "team:eng",
            "深色主题",
            [1.0, 0.0],
            filters=RecallFilters(fact_types=[]),
        )


async def test_postgres_get_memory_pushes_tenant_rls_and_acl_sql() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    ctx = RequestContext(
        tenant_id="tenant_gm", user_id="alice", agent_id="claude", roles=["member"]
    )
    item = MemoryItem(
        id="mem_pg_1",
        tenant_id="tenant_gm",
        space_id="personal:alice",
        user_id="alice",
        agent_id="claude",
        visibility=Visibility.PRIVATE,
        uri_path="mem://personal/alice/memories/note.md",
        text="PG 单条查询测试",
        content_hash="h_pg_1",
        source_ids=["src_pg_1"],
    )

    pool.fetchone_queue.append(_fake_item_row(item))
    pool.fetchall_queue.append([{"memory_id": "mem_pg_1", "source_id": "src_pg_1"}])
    got = await repo.get_memory(ctx, "mem_pg_1")
    assert got is not None and got.id == "mem_pg_1"
    assert got.source_ids == ["src_pg_1"]
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("tenant_gm",))
    get_sql, get_params = pool.executed[1]
    assert "m.status != 'deleted'" in get_sql
    assert "m.tenant_id = %s" in get_sql
    assert "(m.visibility = 'private' AND m.user_id = %s)" in get_sql
    assert get_params[0] == "mem_pg_1"
    assert get_params[1] == "tenant_gm"

    pool.executed.clear()
    pool.fetchone_queue.append(None)
    assert await repo.get_memory(ctx, "missing_id") is None


async def test_postgres_save_source_by_external_ref_rls_and_race_idempotency() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    ctx = RequestContext(
        tenant_id="tenant_evt", user_id="alice", agent_id="claude", roles=["owner"]
    )
    evt_src = MemorySource(
        id="src_evt_pg_1",
        tenant_id="tenant_evt",
        space_id="team:eng",
        subject_id="cust_1",
        kind="event",
        external_ref="ord-evt-100",
        content='{"order_id":"ORD-100","status":"paid"}',
        content_hash="h_evt_100",
        operation_id="op_evt_100",
    )

    # 1. First insert: pre-SELECT misses, ON CONFLICT ... RETURNING * returns inserted row
    pool.fetchone_queue.extend([None, _fake_source_row(evt_src)])
    saved, created = await repo.save_source_by_external_ref(ctx, evt_src)
    assert created is True
    assert saved.id == "src_evt_pg_1"
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("tenant_evt",))
    assert "external_ref = %s" in pool.executed[1][0]
    assert "ON CONFLICT (tenant_id, space_id, kind, external_ref)" in pool.executed[2][0]
    assert "WHERE external_ref IS NOT NULL AND deleted_at IS NULL" in pool.executed[2][0]

    # 2. Pre-SELECT hit returns (existing, False) without INSERT and remembers source tenant
    pool.executed.clear()
    pool.fetchone_queue.append(_fake_source_row(evt_src))
    replay, created_replay = await repo.save_source_by_external_ref(
        ctx, evt_src.model_copy(update={"id": "src_evt_pg_dup", "content_hash": "h_other"})
    )
    assert created_replay is False
    assert replay.id == "src_evt_pg_1"
    assert not any("INSERT INTO memory_sources" in sql for sql, _ in pool.executed)

    pool.executed.clear()
    await repo.mark_sources_status(["src_evt_pg_1"], ExtractStatus.DONE)
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("tenant_evt",))

    # 3. Concurrent race: pre-SELECT misses, INSERT ON CONFLICT returns None -> post-SELECT wins
    pool.executed.clear()
    pool.fetchone_queue.extend([None, None, _fake_source_row(evt_src)])
    raced, created_raced = await repo.save_source_by_external_ref(
        ctx, evt_src.model_copy(update={"id": "src_evt_pg_race"})
    )
    assert created_raced is False
    assert raced.id == "src_evt_pg_1"

    # 4. external_ref=None or whitespace normalizes to None and falls back to save_source
    pool.executed.clear()
    no_ref = evt_src.model_copy(update={"id": "src_no_ref", "external_ref": "   "})
    pool.fetchone_queue.append(_fake_source_row(no_ref.model_copy(update={"external_ref": None})))
    saved_nr, created_nr = await repo.save_source_by_external_ref(ctx, no_ref)
    assert created_nr is False
    assert saved_nr.id == "src_no_ref"
    assert saved_nr.external_ref is None
    assert "content_hash = %s" in pool.executed[1][0]
    assert "external_ref IS NULL AND deleted_at IS NULL" in pool.executed[1][0]

    # 5. save_source with non-empty external_ref delegates cleanly to save_source_by_external_ref
    pool.executed.clear()
    pool.fetchone_queue.append(_fake_source_row(evt_src))
    delegated, created_del = await repo.save_source(ctx, evt_src)
    assert created_del is False
    assert delegated.id == "src_evt_pg_1"
    assert "external_ref = %s" in pool.executed[1][0]


async def test_postgres_slots_cas_bitemporal_acl_and_jsonb_scalars() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(
        tenant_id="tenant_slot", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    t1 = datetime(2026, 1, 10, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 2, 10, 10, 0, tzinfo=UTC)
    schema = SlotSchemaSpec(
        value_type=SlotValueType.STRING,
        allowed_values=["free", "pro", "enterprise"],
    )

    slot_v1 = MemorySlot(
        id="slot_pg_v1",
        tenant_id="tenant_slot",
        space_id="team:eng",
        subject_id="alice",
        agent_id="agent_a",
        slot_key="account.tier",
        value="enterprise",
        value_type=SlotValueType.STRING,
        schema_spec=schema,
        visibility=Visibility.TEAM,
        uri_path="mem://team/eng/slots/account.tier.md",
        valid_from=t1,
        version=1,
        updated_by="alice",
    )
    expected_lock_key = json.dumps(
        ["memohub:slot", "tenant_slot", "team:eng", "alice", "account.tier"],
        separators=(",", ":"),
        ensure_ascii=True,
    )
    assert "\x00" not in expected_lock_key

    # 1. upsert_slot create: sets tenant RLS, acquires pg_advisory_xact_lock BEFORE FOR UPDATE,
    #    checks historical PK id collision, binds Jsonb scalar, inserts slot_create revision
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "alice", "has_write_acl": True},
            None,  # active slot SELECT FOR UPDATE
            None,  # SELECT 1 FROM memory_slots WHERE id = %s
            _fake_slot_row(slot_v1),
        ]
    )
    created = await repo.upsert_slot(alice, slot_v1, expected_version=0, reason="init")
    assert created.value == "enterprise"
    assert isinstance(created.value, str)
    assert created.schema_spec == schema
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("tenant_slot",))
    assert pool.executed[2] == (
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (expected_lock_key,),
    )
    assert "FOR UPDATE" in pool.executed[3][0]
    insert_sql, insert_params = pool.executed[5]
    assert "INSERT INTO memory_slots" in insert_sql
    assert any(isinstance(p, Jsonb) and p.obj == "enterprise" for p in insert_params)
    assert "INSERT INTO memory_revisions" in pool.executed[6][0]
    assert "slot_create" in pool.executed[6][1]

    # 1b. Historical slot.id collision mints a fresh PK id automatically
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "alice", "has_write_acl": True},
            None,  # no active slot (previously invalidated)
            {"?column?": 1},  # slot_pg_v1 already exists as historical row!
            _fake_slot_row(slot_v1.model_copy(update={"id": "slot_fresh_id"})),
        ]
    )
    recreated = await repo.upsert_slot(alice, slot_v1, expected_version=0, reason="recreate")
    assert recreated.id == "slot_fresh_id"
    recreate_insert_params = pool.executed[5][1]
    assert recreate_insert_params[0] != "slot_pg_v1"

    # 1c. Incoming AGENT spoofing and unauthorized RESTRICTED writes rejected before lock/insert
    pool.executed.clear()
    with pytest.raises(PermissionError):
        await repo.upsert_slot(
            alice,
            slot_v1.model_copy(
                update={"visibility": Visibility.AGENT, "agent_id": "agent_spoof"}
            ),
        )
    assert pool.executed == []

    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "boss", "has_write_acl": True},
            None,  # restricted URI write ACL denied
        ]
    )
    with pytest.raises(PermissionError):
        await repo.upsert_slot(
            alice,
            slot_v1.model_copy(
                update={
                    "visibility": Visibility.RESTRICTED,
                    "uri_path": "mem://team/eng/secret_10/p0.md",
                }
            ),
        )
    rest_write_sql = pool.executed[2][0]
    assert "LENGTH(a.resource_uri_prefix) > 0" in rest_write_sql
    assert "RIGHT(a.resource_uri_prefix, 1)" in rest_write_sql
    assert "a.resource_uri_prefix || '/'" in rest_write_sql
    assert not any("INSERT INTO memory_slots" in sql for sql, _ in pool.executed)

    # 2. upsert_slot CAS conflict raises ConflictError and rolls back without mutating
    pool.executed.clear()
    pool.tx_events.clear()
    slot_v2_existing = slot_v1.model_copy(update={"id": "slot_pg_v2", "version": 2})
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "alice", "has_write_acl": True},
            _fake_slot_row(slot_v2_existing),
        ]
    )
    with pytest.raises(ConflictError) as cas_err:
        await repo.upsert_slot(
            alice,
            slot_v1.model_copy(update={"value": "pro", "valid_from": t2}),
            expected_version=1,
        )
    assert cas_err.value.expected_version == 1
    assert cas_err.value.actual_version == 2
    assert pool.tx_events == ["begin", "rollback"]
    assert not any("UPDATE memory_slots" in sql for sql, _ in pool.executed)

    # 3. get_slot decodes numeric string JSONB scalar "123" as str, enforces safe URI boundary
    #    and deterministic tie-break ordering
    pool.executed.clear()
    numeric_str_slot = slot_v1.model_copy(
        update={"id": "slot_num_str", "slot_key": "code.pin", "value": "123", "schema_spec": None}
    )
    pool.fetchone_queue.append(_fake_slot_row(numeric_str_slot))
    got_str = await repo.get_slot(alice, "team:eng", "alice", "code.pin", as_of=t2)
    assert got_str is not None
    assert got_str.value == "123" and isinstance(got_str.value, str)
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("tenant_slot",))
    get_sql = pool.executed[1][0]
    assert "(s.visibility = 'private' AND s.subject_id = %s)" in get_sql
    assert "LENGTH(a.resource_uri_prefix) > 0" in get_sql
    assert "RIGHT(a.resource_uri_prefix, 1)" in get_sql
    assert "LEFT(s.uri_path, LENGTH(a.resource_uri_prefix)) = a.resource_uri_prefix" in get_sql
    assert "a.resource_uri_prefix || '/'" in get_sql
    assert "s.status != 'deleted' AND s.valid_from <= %s" in get_sql
    assert "ORDER BY s.valid_from DESC, s.version DESC, s.recorded_at DESC, s.id DESC" in get_sql

    # 4. list_slots pushes escaped LIKE prefix, 4-tier ACL, and deterministic ROW_NUMBER window
    pool.executed.clear()
    pool.fetchall_queue.append([_fake_slot_row(slot_v1)])
    listed = await repo.list_slots(alice, "team:eng", subject_id="alice", prefix="a_b%", as_of=t2)
    assert [s.slot_key for s in listed] == ["account.tier"]
    list_sql, list_params = pool.executed[1]
    normalized_list_sql = " ".join(list_sql.split())
    assert "ROW_NUMBER() OVER" in normalized_list_sql
    assert "PARTITION BY s.subject_id, s.slot_key" in normalized_list_sql
    assert (
        "ORDER BY s.valid_from DESC, s.version DESC, s.recorded_at DESC, s.id DESC"
        in normalized_list_sql
    )
    assert "s.slot_key LIKE %s ESCAPE" in list_sql
    assert r"a\_b\%%" in list_params
    assert "(s.visibility = 'private' AND s.subject_id = %s)" in list_sql

    # 5. invalidate_slot acquires pg_advisory_xact_lock BEFORE FOR UPDATE, checks CAS, writes rev
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "alice", "has_write_acl": True},
            _fake_slot_row(slot_v1),
        ]
    )
    ok = await repo.invalidate_slot(
        alice, "team:eng", "alice", "account.tier", t2, expected_version=1, reason="retired"
    )
    assert ok is True
    assert pool.executed[2] == (
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (expected_lock_key,),
    )
    assert "FOR UPDATE" in pool.executed[3][0]
    assert "UPDATE memory_slots" in pool.executed[4][0]
    assert "INSERT INTO memory_revisions" in pool.executed[5][0]
    assert "slot_invalidate" in pool.executed[5][1]

    # 6. Concurrent first-create race on uq_slots_active translates UniqueViolation -> ConflictError
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "alice", "has_write_acl": True},
            None,
            None,
        ]
    )

    def _raise_active_race(sql: str, _params: Any) -> None:
        if "INSERT INTO memory_slots" in sql:
            raise psycopg.errors.UniqueViolation("duplicate key value violates uq_slots_active")

    pool.on_execute = _raise_active_race
    try:
        with pytest.raises(ConflictError) as race_err:
            await repo.upsert_slot(alice, slot_v1, expected_version=0)
        assert race_err.value.expected_version == 0
        assert race_err.value.actual_version == 1
    finally:
        pool.on_execute = None


async def test_postgres_slot_advisory_lock_key_is_psycopg_text_safe() -> None:
    # Sanity check: psycopg3 StrDumper rejects NUL bytes in TEXT/AUTO format.
    with pytest.raises(psycopg.DataError):
        Transformer().dump_sequence(["memohub:slot:a\x00b"], [PyFormat.TEXT])

    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    t1 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)

    def _assert_advisory_locks_dumpable() -> list[str]:
        lock_calls = [
            (sql, params)
            for sql, params in pool.executed
            if "pg_advisory_xact_lock" in sql
        ]
        assert lock_calls
        keys: list[str] = []
        for _sql, params in lock_calls:
            assert isinstance(params, tuple)
            assert len(params) == 1
            lock_key = params[0]
            assert isinstance(lock_key, str)
            assert "\x00" not in lock_key
            assert lock_key.isascii()
            dumped_text = Transformer().dump_sequence(
                list(params), [PyFormat.TEXT] * len(params)
            )
            dumped_auto = Transformer().dump_sequence(
                list(params), [PyFormat.AUTO] * len(params)
            )
            assert len(dumped_text) == 1
            assert len(dumped_auto) == 1
            keys.append(lock_key)
        return keys

    cases = [
        ("tenant_slot", "team:eng", "alice", "account.tier"),
        ("t\x00:1", 'team:"a,b"', "alice\\x00\x00", "k\x00[1]"),
        ("a:b", "c", "d", "e"),
        ("a", "b:c", "d", "e"),
        ("a\x00b", "c", "d", "e"),
        ("a\\u0000b", "c", "d", "e"),
    ]
    seen_keys: set[str] = set()
    for idx, (tenant_id, space_id, subject_id, slot_key) in enumerate(cases):
        ctx = RequestContext(
            tenant_id=tenant_id,
            user_id=subject_id,
            agent_id="agent_a",
            roles=["member"],
        )
        slot = MemorySlot(
            id=f"slot_lock_{idx}",
            tenant_id=tenant_id,
            space_id=space_id,
            subject_id=subject_id,
            agent_id="agent_a",
            slot_key=slot_key,
            value="v1",
            value_type=SlotValueType.STRING,
            visibility=Visibility.TEAM,
            uri_path=f"mem://team/eng/slots/{idx}.md",
            valid_from=t1,
            version=1,
            updated_by=subject_id,
        )

        pool.executed.clear()
        pool.fetchone_queue.extend(
            [
                {"kind": "team", "owner_id": subject_id, "has_write_acl": True},
                None,
                None,
                _fake_slot_row(slot),
            ]
        )
        await repo.upsert_slot(ctx, slot, expected_version=0, reason="lock_test")
        upsert_keys = _assert_advisory_locks_dumpable()

        pool.executed.clear()
        pool.fetchone_queue.extend(
            [
                {"kind": "team", "owner_id": subject_id, "has_write_acl": True},
                _fake_slot_row(slot),
            ]
        )
        await repo.invalidate_slot(ctx, space_id, subject_id, slot_key, t1, expected_version=1)
        invalidate_keys = _assert_advisory_locks_dumpable()

        assert upsert_keys == invalidate_keys
        seen_keys.update(upsert_keys)

    assert len(seen_keys) == len(cases)


async def test_postgres_save_event_and_slots_advisory_locks_and_rollback_hygiene() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(
        tenant_id="tenant_ev_pg", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    t1 = datetime(2026, 4, 1, 10, 0, tzinfo=UTC)
    space = SpaceRecord(
        id="team:ops",
        tenant_id="tenant_ev_pg",
        kind=SpaceKind.TEAM,
        owner_id="alice",
        default_visibility=Visibility.TEAM,
    )
    source = MemorySource(
        id="src_ev_pg_1",
        tenant_id="tenant_ev_pg",
        space_id="team:ops",
        subject_id="alice",
        kind="event",
        external_ref="evt-pg-atomic-1",
        content="Order paid",
        content_hash="h_ev_pg_1",
        visibility=Visibility.TEAM,
        occurred_at=t1,
        operation_id="op_ev_pg_1",
    )
    # Intentionally unsorted order ("z.key", "a.key") -> PG advisory locks MUST sort!
    slot_z = MemorySlot(
        id="slot_pg_z",
        tenant_id="tenant_ev_pg",
        space_id="team:ops",
        subject_id="bob",
        slot_key="z.key",
        value="zv",
        value_type=SlotValueType.STRING,
        visibility=Visibility.TEAM,
        uri_path="mem://team/ops/slots/z.key.md",
        valid_from=t1,
        updated_by="alice",
    )
    slot_a = MemorySlot(
        id="slot_pg_a",
        tenant_id="tenant_ev_pg",
        space_id="team:ops",
        subject_id="alice",
        slot_key="a.key",
        value="av",
        value_type=SlotValueType.STRING,
        visibility=Visibility.TEAM,
        uri_path="mem://team/ops/slots/a.key.md",
        valid_from=t1,
        updated_by="alice",
    )

    def _fake_source_row(src: MemorySource) -> dict[str, Any]:
        return {
            "id": src.id,
            "tenant_id": src.tenant_id,
            "space_id": src.space_id,
            "subject_id": src.subject_id,
            "agent_id": src.agent_id,
            "kind": src.kind,
            "external_ref": src.external_ref,
            "content": src.content,
            "content_hash": src.content_hash,
            "pii_redacted": src.pii_redacted,
            "matched_guard_rules_json": list(src.matched_guard_rules),
            "trust_level": src.trust_level,
            "visibility": src.visibility.value,
            "uri_hint": src.uri_hint,
            "occurred_at": src.occurred_at,
            "operation_id": src.operation_id,
            "extract_status": src.extract_status.value,
            "metadata_json": dict(src.metadata),
            "created_at": src.created_at,
            "deleted_at": src.deleted_at,
        }

    # 1. Commit path: sorted advisory locks acquired BEFORE queries; _source_tenants cached
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "alice", "has_write_acl": True},  # space write row
            {
                "id": "team:ops",
                "tenant_id": "tenant_ev_pg",
                "kind": "team",
                "owner_id": "alice",
                "default_visibility": "team",
                "config_json": {},
                "created_at": t1,
            },  # _ensure_space_in_tx SELECT
            None,  # _save_source_by_external_ref_in_tx pre-check
            _fake_source_row(source),  # INSERT INTO memory_sources RETURNING *
            None,  # slot_z active FOR UPDATE
            None,  # slot_z id collision check
            _fake_slot_row(slot_z.model_copy(update={"source_id": source.id})),
            None,  # slot_a active FOR UPDATE
            None,  # slot_a id collision check
            _fake_slot_row(slot_a.model_copy(update={"source_id": source.id})),
        ]
    )
    saved_src, created, saved_slots = await repo.save_event_and_slots(
        alice, space, source, [slot_z, slot_a], reason="pg_atomic"
    )
    assert created is True
    assert saved_src.id == "src_ev_pg_1"
    assert [s.slot_key for s in saved_slots] == ["z.key", "a.key"]
    assert pool.tx_events == ["begin", "commit"]
    assert repo._source_tenants.get("src_ev_pg_1") == "tenant_ev_pg"

    lock_keys = [
        json.loads(params[0])
        for sql, params in pool.executed
        if "pg_advisory_xact_lock" in sql
    ]
    assert lock_keys == [
        ["memohub:slot", "tenant_ev_pg", "team:ops", "alice", "a.key"],
        ["memohub:slot", "tenant_ev_pg", "team:ops", "bob", "z.key"],
    ]
    first_lock_idx = next(
        i for i, (sql, _) in enumerate(pool.executed) if "pg_advisory_xact_lock" in sql
    )
    first_space_idx = next(
        i for i, (sql, _) in enumerate(pool.executed) if "FROM spaces" in sql
    )
    assert first_lock_idx < first_space_idx

    # 2. Rollback path: failure on slot #2 rolls back tx and MUST NOT cache _source_tenants
    pool.executed.clear()
    pool.tx_events.clear()
    bad_source = source.model_copy(update={"id": "src_ev_pg_rolled_back", "external_ref": "evt-rb"})
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "alice", "has_write_acl": True},
            {
                "id": "team:ops",
                "tenant_id": "tenant_ev_pg",
                "kind": "team",
                "owner_id": "alice",
                "default_visibility": "team",
                "config_json": {},
                "created_at": t1,
            },
            None,
            _fake_source_row(bad_source),
            None,  # slot_z active FOR UPDATE
            None,  # slot_z id collision check
            _fake_slot_row(slot_z.model_copy(update={"source_id": bad_source.id})),
            None,  # slot_a active FOR UPDATE
        ]
    )

    def _fail_slot_a_validator(_slot: MemorySlot, _schema: SlotSchemaSpec | None) -> None:
        if _slot.slot_key == "a.key":
            raise ValueError("simulated slot #2 failure")

    with pytest.raises(ValueError, match="simulated slot #2 failure"):
        await repo.save_event_and_slots(
            alice,
            space,
            bad_source,
            [slot_z, slot_a],
            schema_validator=_fail_slot_a_validator,
        )
    assert pool.tx_events == ["begin", "rollback"]
    assert "src_ev_pg_rolled_back" not in repo._source_tenants


async def test_postgres_decide_review_for_update_advisory_lock_and_rollback_on_drift() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    owner = RequestContext(tenant_id="t_pg_rev", user_id="owner", roles=["owner"])
    t0 = datetime(2026, 7, 1, 9, 0, tzinfo=UTC)

    # 1. Approve slot_update acquires FOR UPDATE on review_queue + advisory lock + slot FOR UPDATE
    review_row = {
        "id": "revq_pg_1",
        "tenant_id": "t_pg_rev",
        "space_id": "team:eng",
        "subject_id": "svc",
        "kind": "slot_update",
        "status": "pending",
        "visibility": "team",
        "uri_path": "mem://team/eng/slots/account.tier.md",
        "target_key": "account.tier",
        "expected_version": 1,
        "payload_json": {"proposed_value": "pro"},
        "snapshot_json": {},
        "submitted_by": "bob",
        "submitted_agent_id": "claude",
        "decided_by": None,
        "decision_reason": "",
        "created_at": t0,
        "decided_at": None,
        "retracted_at": None,
    }
    existing_slot_row = {
        "id": "slot_pg_v1",
        "tenant_id": "t_pg_rev",
        "space_id": "team:eng",
        "subject_id": "svc",
        "agent_id": "claude",
        "slot_key": "account.tier",
        "value_json": "free",
        "value_type": "string",
        "schema_spec_json": None,
        "visibility": "team",
        "uri_path": "mem://team/eng/slots/account.tier.md",
        "source_id": None,
        "valid_from": t0,
        "valid_to": None,
        "recorded_at": t0,
        "expired_at": None,
        "status": "active",
        "version": 2,  # drifted from expected_version=1
        "updated_by": "owner",
    }
    pool.fetchone_queue.extend(
        [
            review_row,
            {
                "id": "team:eng",
                "tenant_id": "t_pg_rev",
                "kind": "team",
                "owner_id": "owner",
                "default_visibility": "team",
                "config_json": {},
                "created_at": t0,
                "has_admin_acl": False,
            },
            existing_slot_row,
        ]
    )
    with pytest.raises(ConflictError) as exc:
        await repo.decide_review(
            owner,
            "team:eng",
            "revq_pg_1",
            action="approve",
            materialized_slot=MemorySlot(
                id="slot_pg_v2",
                tenant_id="t_pg_rev",
                space_id="team:eng",
                subject_id="svc",
                slot_key="account.tier",
                value="pro",
                value_type=SlotValueType.STRING,
                visibility=Visibility.TEAM,
                uri_path="mem://team/eng/slots/account.tier.md",
                updated_by="owner",
            ),
        )
    assert exc.value.expected_version == 1
    assert exc.value.actual_version == 2
    assert pool.tx_events == ["begin", "rollback"]
    sqls = [sql for sql, _ in pool.executed]
    assert any("FROM review_queue" in s and "FOR UPDATE" in s for s in sqls)
    assert any("pg_advisory_xact_lock" in s for s in sqls)
    assert any("FROM memory_slots" in s and "FOR UPDATE" in s for s in sqls)


@pytest.mark.postgres
def test_postgres_live_contract_suite() -> None:
    dsn = os.getenv("MEMOHUB_TEST_POSTGRES_DSN", "").strip()
    if not dsn:
        pytest.skip("MEMOHUB_TEST_POSTGRES_DSN not set")

    async def _run() -> None:
        repo = PostgresRepository(dsn, embedding_dim=16)
        await repo.init_schema()
        try:
            await run_storage_contract_suite(repo, dim=16)
        finally:
            await repo.close()

    import asyncio
    import sys

    if sys.platform == "win32":
        asyncio.run(_run(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(_run())

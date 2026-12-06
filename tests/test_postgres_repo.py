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
    ColdArchiveBlob,
    EntityAliasRecord,
    EntityRecord,
    ErasureRequestRecord,
    ErasureStatus,
    ExtractStatus,
    FactType,
    LinkType,
    MemoryItem,
    MemoryLayer,
    MemoryLink,
    MemoryResource,
    MemorySlot,
    MemorySource,
    MentalModelRecord,
    PostScanVerificationResult,
    RecallFilters,
    RequestContext,
    ResourceChunk,
    SlotSchemaSpec,
    SlotValueType,
    SpaceKind,
    SpaceRecord,
    SubjectKeyRecord,
    TenantQuotaRecord,
    UsageLedgerEntry,
    UsageOperation,
    UserProfile,
    Visibility,
    compute_subject_key_hash,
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
    "entities",
    "memory_links",
    "subject_keys",
    "cold_archive_blobs",
    "erasure_requests",
    "tenant_quotas",
    "usage_ledger",
    "memory_resources",
    "resource_chunks",
    "memory_tags",
    "mental_models",
    "entity_aliases",
    "scoped_api_keys",
    "memory_attachments",
    "sync_connectors",
    "sync_cursors",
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


def _fake_entity_row(entity: EntityRecord) -> dict[str, Any]:
    return {
        "id": entity.id,
        "tenant_id": entity.tenant_id,
        "space_id": entity.space_id,
        "visibility": entity.visibility.value,
        "owner_scope": entity.owner_scope,
        "user_id": entity.user_id,
        "agent_id": entity.agent_id,
        "uri_path": entity.uri_path,
        "name": entity.name,
        "canonical_name": entity.canonical_name,
        "entity_type": entity.entity_type,
        "mention_count": entity.mention_count,
        "created_at": entity.created_at,
        "updated_at": entity.updated_at,
    }


def _fake_link_row(link: MemoryLink) -> dict[str, Any]:
    return {
        "id": link.id,
        "tenant_id": link.tenant_id,
        "space_id": link.space_id,
        "from_memory_id": link.from_memory_id,
        "to_memory_id": link.to_memory_id,
        "link_type": link.link_type.value,
        "entity_id": link.entity_id,
        "weight": link.weight,
        "created_at": link.created_at,
    }


def _assert_sql_placeholders_balanced(pool: _FakePool) -> None:
    for sql, params in pool.executed:
        expected = sql.count("%s")
        actual = 0 if params is None else len(params)
        assert expected == actual, f"Placeholder mismatch ({expected} != {actual}) in SQL:\n{sql}"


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

    assert len(_TENANT_TABLES) == 25
    assert PostgresRepository._TENANT_TABLES == _TENANT_TABLES
    for table in _TENANT_TABLES:
        assert re.search(rf"CREATE TABLE IF NOT EXISTS {table}\b", ddl), table
        assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in ddl
        assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in ddl
        assert f"CREATE POLICY {table}_tenant_isolation ON {table}" in ddl
        assert ddl.count("current_setting('app.tenant_id', true)") >= len(_TENANT_TABLES)

    # subject_keys MUST NEVER persist plaintext subject_id column
    skey_match = re.search(
        r"CREATE TABLE IF NOT EXISTS subject_keys\s*\((.*?)\);",
        ddl,
        flags=re.DOTALL,
    )
    assert skey_match is not None
    skey_body = skey_match.group(1)
    assert "subject_id_hash TEXT NOT NULL" in skey_body
    assert not re.search(r"(?m)^\s*subject_id\s+TEXT\b", skey_body)
    assert "idx_subject_keys_lookup" in ddl
    assert "idx_cold_archive_tenant_space_subj" in ddl
    assert "idx_cold_archive_tenant_subj" in ddl

    # erasure_requests MUST NEVER persist plaintext subject_id column (both PG and SQLite)
    ereq_match = re.search(
        r"CREATE TABLE IF NOT EXISTS erasure_requests\s*\((.*?)\);",
        ddl,
        flags=re.DOTALL,
    )
    assert ereq_match is not None
    ereq_body = ereq_match.group(1)
    assert "subject_id_hash TEXT NOT NULL" in ereq_body
    assert not re.search(r"(?m)^\s*subject_id\s+TEXT\b", ereq_body)
    assert "idx_erasure_requests_tenant_created" in ddl
    assert "idx_erasure_requests_tenant_subj_hash" in ddl
    sqlite_006 = (
        _REPO_ROOT
        / "src"
        / "memohub"
        / "storage"
        / "migrations"
        / "sqlite"
        / "006_v10_erasure_requests.sql"
    )
    assert sqlite_006.is_file()
    sqlite_006_ddl = sqlite_006.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS erasure_requests" in sqlite_006_ddl
    assert "subject_id_hash TEXT NOT NULL" in sqlite_006_ddl
    assert not re.search(r"(?m)^\s*subject_id\s+TEXT\b", sqlite_006_ddl)
    assert "idx_erasure_requests_tenant_created" in sqlite_006_ddl
    assert "idx_erasure_requests_tenant_subj_hash" in sqlite_006_ddl

    # 007_v10_quotas_and_ledger: symmetric tables, indexes, zero-PII usage_ledger & PG FORCE RLS
    tq_match = re.search(
        r"CREATE TABLE IF NOT EXISTS tenant_quotas\s*\((.*?)\);",
        ddl,
        flags=re.DOTALL,
    )
    assert tq_match is not None
    tq_body = tq_match.group(1)
    assert "monthly_token_budget BIGINT" in tq_body
    assert "max_storage_bytes BIGINT" in tq_body
    assert "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()" in tq_body

    ul_match = re.search(
        r"CREATE TABLE IF NOT EXISTS usage_ledger\s*\((.*?)\);",
        ddl,
        flags=re.DOTALL,
    )
    assert ul_match is not None
    ul_body = ul_match.group(1)
    assert not re.search(r"(?m)^\s*(?:subject_id|user_id)\b", ul_body)
    assert "cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0" in ul_body
    assert "estimated BOOLEAN NOT NULL DEFAULT FALSE" in ul_body
    assert "latency_ms DOUBLE PRECISION NOT NULL DEFAULT 0.0" in ul_body
    assert "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()" in ul_body
    for idx_name in (
        "idx_usage_ledger_tenant_created",
        "idx_usage_ledger_tenant_op_created",
        "idx_usage_ledger_tenant_space_created",
    ):
        assert idx_name in ddl, idx_name

    sqlite_007 = (
        _REPO_ROOT
        / "src"
        / "memohub"
        / "storage"
        / "migrations"
        / "sqlite"
        / "007_v10_quotas_and_ledger.sql"
    )
    assert sqlite_007.is_file()
    sqlite_007_ddl = sqlite_007.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS tenant_quotas" in sqlite_007_ddl
    assert "CREATE TABLE IF NOT EXISTS usage_ledger" in sqlite_007_ddl
    assert not re.search(r"(?m)^\s*(?:subject_id|user_id)\b", sqlite_007_ddl)
    for idx_name in (
        "idx_usage_ledger_tenant_created",
        "idx_usage_ledger_tenant_op_created",
        "idx_usage_ledger_tenant_space_created",
    ):
        assert idx_name in sqlite_007_ddl, idx_name

    # 008_v11_resources_and_tags: symmetric tables, v1.2 columns, HNSW/GIN/FTS5 & PG FORCE RLS
    res_match = re.search(
        r"CREATE TABLE IF NOT EXISTS memory_resources\s*\((.*?)\);",
        ddl,
        flags=re.DOTALL,
    )
    assert res_match is not None
    res_body = res_match.group(1)
    for col in (
        "media_type",
        "attachment_uri",
        "source_connector",
        "external_etag",
        "external_ref",
    ):
        assert col in res_body, col
    assert "idx_rchunks_embedding_hnsw" in ddl
    assert "idx_rchunks_fts_gin" in ddl
    assert "idx_tags_tenant_space_tag" in ddl

    sqlite_008 = (
        _REPO_ROOT
        / "src"
        / "memohub"
        / "storage"
        / "migrations"
        / "sqlite"
        / "008_v11_resources_and_tags.sql"
    )
    assert sqlite_008.is_file()
    sqlite_008_ddl = sqlite_008.read_text(encoding="utf-8")
    for tbl in ("memory_resources", "resource_chunks", "memory_tags", "resource_chunks_fts"):
        assert tbl in sqlite_008_ddl, tbl
    for col in (
        "media_type",
        "attachment_uri",
        "source_connector",
        "external_etag",
        "external_ref",
    ):
        assert col in sqlite_008_ddl, col

    # 011_v12_attachments: symmetric memory_attachments table, indexes & 23rd PG FORCE RLS
    att_match = re.search(
        r"CREATE TABLE IF NOT EXISTS memory_attachments\s*\((.*?)\);",
        ddl,
        flags=re.DOTALL,
    )
    assert att_match is not None
    att_body = att_match.group(1)
    for col in (
        "modality",
        "byte_size",
        "sha256",
        "storage_backend",
        "blob_uri",
        "encrypted",
        "kek_id",
        "subject_key_hash",
        "ingest_mode",
        "parse_mode",
        "parse_status",
        "matched_guard_rules_json",
        "tags_json",
        "metadata_json",
    ):
        assert col in att_body, col
    for idx_name in (
        "idx_attachments_active_sha256",
        "idx_attachments_tenant_space_status",
        "idx_attachments_tenant_space_subj",
        "idx_attachments_tenant_space_uri",
        "idx_attachments_tenant_parse_status",
    ):
        assert idx_name in ddl, idx_name

    sqlite_011 = (
        _REPO_ROOT
        / "src"
        / "memohub"
        / "storage"
        / "migrations"
        / "sqlite"
        / "011_v12_attachments.sql"
    )
    assert sqlite_011.is_file()
    sqlite_011_ddl = sqlite_011.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS memory_attachments" in sqlite_011_ddl
    for idx_name in (
        "idx_attachments_active_sha256",
        "idx_attachments_tenant_space_status",
        "idx_attachments_tenant_space_subj",
        "idx_attachments_tenant_space_uri",
        "idx_attachments_tenant_parse_status",
    ):
        assert idx_name in sqlite_011_ddl, idx_name

    # 012_v12_connectors_and_cursors: symmetric sync_connectors & sync_cursors + 25 PG FORCE RLS
    sc_match = re.search(
        r"CREATE TABLE IF NOT EXISTS sync_connectors\s*\((.*?)\);",
        ddl,
        flags=re.DOTALL,
    )
    assert sc_match is not None
    sc_body = sc_match.group(1)
    for col in (
        "kind",
        "name",
        "visibility",
        "uri_path",
        "credential_ref",
        "config_json",
        "status",
        "last_sync_at",
        "last_error",
        "created_by",
    ):
        assert col in sc_body, col
    assert "UNIQUE (tenant_id, space_id, kind, name)" in sc_body

    cur_match = re.search(
        r"CREATE TABLE IF NOT EXISTS sync_cursors\s*\((.*?)\);",
        ddl,
        flags=re.DOTALL,
    )
    assert cur_match is not None
    cur_body = cur_match.group(1)
    for col in (
        "connector_id",
        "external_id",
        "external_etag",
        "content_sha256",
        "resource_id",
        "attachment_id",
        "source_id",
        "status",
        "last_synced_at",
        "tombstoned_at",
        "metadata_json",
    ):
        assert col in cur_body, col
    assert "UNIQUE (tenant_id, connector_id, external_id)" in cur_body

    sqlite_012 = (
        _REPO_ROOT
        / "src"
        / "memohub"
        / "storage"
        / "migrations"
        / "sqlite"
        / "012_v12_connectors_and_cursors.sql"
    )
    assert sqlite_012.is_file()
    sqlite_012_ddl = sqlite_012.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS sync_connectors" in sqlite_012_ddl
    assert "CREATE TABLE IF NOT EXISTS sync_cursors" in sqlite_012_ddl
    assert "UNIQUE (tenant_id, space_id, kind, name)" in sqlite_012_ddl
    assert "UNIQUE (tenant_id, connector_id, external_id)" in sqlite_012_ddl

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
    # All 102 abstract methods of StorageRepository must be concrete on PostgresRepository
    abstract_methods = {
        name
        for name, val in inspect.getmembers(StorageRepository)
        if getattr(val, "__isabstractmethod__", False)
    }
    assert len(abstract_methods) == 102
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
    assert len(delete_sqls) == 19
    assert any("DELETE FROM memory_slots" in sql for sql in delete_sqls)
    assert any("DELETE FROM review_queue" in sql for sql in delete_sqls)
    assert any("DELETE FROM memory_links" in sql for sql in delete_sqls)
    assert any("DELETE FROM entities" in sql for sql in delete_sqls)
    assert any("DELETE FROM cold_archive_blobs" in sql for sql in delete_sqls)
    assert any("DELETE FROM memory_resources" in sql for sql in delete_sqls)
    assert any("DELETE FROM resource_chunks" in sql for sql in delete_sqls)
    assert any("DELETE FROM memory_tags" in sql for sql in delete_sqls)
    assert any("DELETE FROM mental_models" in sql for sql in delete_sqls)
    assert any("DELETE FROM entity_aliases" in sql for sql in delete_sqls)
    assert any("DELETE FROM memory_attachments" in sql for sql in delete_sqls)
    cur_del_idx = next(i for i, sql in enumerate(delete_sqls) if "DELETE FROM sync_cursors" in sql)
    conn_del_idx = next(
        i for i, sql in enumerate(delete_sqls) if "DELETE FROM sync_connectors" in sql
    )
    assert cur_del_idx < conn_del_idx
    assert any("UPDATE subject_keys" in sql for sql, _ in pool.executed)
    assert any(
        "DELETE FROM memory_revisions" in sql and "FROM memory_slots" in sql
        for sql in delete_sqls
    )
    for dsql in delete_sqls:
        assert "LEFT(" in dsql and "!= 'personal:'" in dsql
        assert "sp.kind = 'personal'" in dsql
    _assert_sql_placeholders_balanced(pool)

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
        "memory_links": 2,
        "entities": 2,
        "archive_blobs": 2,
        "memory_resources": 2,
        "resource_chunks": 2,
        "memory_tags": 2,
        "mental_models": 2,
        "entity_aliases": 2,
        "scoped_api_keys": 2,
        "memory_attachments": 2,
        "sync_cursors": 2,
        "sync_connectors": 2,
        "destroyed_keys": 2,
    }
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("tenant_rls",))
    _assert_sql_placeholders_balanced(pool)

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


async def test_postgres_upsert_entity_acl_bucket_and_atomic_conflict() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(
        tenant_id="t_graph", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    t0 = datetime(2026, 8, 1, 10, 0, tzinfo=UTC)

    # 1. Pre-SQL guards: cross-tenant, private user mismatch, agent mismatch, empty canonical_name
    with pytest.raises(PermissionError):
        await repo.upsert_entity(
            alice,
            EntityRecord(
                id="ent_xt",
                tenant_id="other_tenant",
                space_id="team:eng",
                visibility=Visibility.TEAM,
                user_id="alice",
                name="MemoHub",
                canonical_name="memohub",
            ),
        )
    with pytest.raises(PermissionError):
        await repo.upsert_entity(
            alice,
            EntityRecord(
                id="ent_priv_other",
                tenant_id="t_graph",
                space_id="team:eng",
                visibility=Visibility.PRIVATE,
                user_id="bob",
                name="Secret",
                canonical_name="secret",
            ),
        )
    with pytest.raises(PermissionError):
        await repo.upsert_entity(
            alice,
            EntityRecord(
                id="ent_agent_other",
                tenant_id="t_graph",
                space_id="team:eng",
                visibility=Visibility.AGENT,
                user_id="alice",
                agent_id="agent_b",
                name="ToolState",
                canonical_name="toolstate",
            ),
        )
    with pytest.raises(ValueError):
        await repo.upsert_entity(
            alice,
            EntityRecord(
                id="ent_empty",
                tenant_id="t_graph",
                space_id="team:eng",
                visibility=Visibility.PRIVATE,
                user_id="alice",
                name="!!!",
                canonical_name="",
            ),
        )
    assert pool.executed == []

    # 2. Unauthorized TEAM entity write in space without write ACL is rejected before INSERT
    pool.fetchone_queue.append({"kind": "team", "owner_id": "boss", "has_write_acl": False})
    with pytest.raises(PermissionError):
        await repo.upsert_entity(
            alice,
            EntityRecord(
                id="ent_team_denied",
                tenant_id="t_graph",
                space_id="team:eng",
                visibility=Visibility.TEAM,
                user_id="alice",
                name="MemoHub",
                canonical_name="memohub",
            ),
        )
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_graph",))
    assert not any("INSERT INTO entities" in sql for sql, _ in pool.executed)
    _assert_sql_placeholders_balanced(pool)

    # 3. Unauthorized RESTRICTED entity write checks boundary-safe URI prefix ACL
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "boss", "has_write_acl": True},
            None,  # restricted URI write ACL denied
        ]
    )
    with pytest.raises(PermissionError):
        await repo.upsert_entity(
            alice,
            EntityRecord(
                id="ent_rest_denied",
                tenant_id="t_graph",
                space_id="team:eng",
                visibility=Visibility.RESTRICTED,
                user_id="alice",
                uri_path="mem://team/eng/finance/q1.md",
                name="Budget",
                canonical_name="budget",
            ),
        )
    rest_sql = pool.executed[2][0]
    assert "RIGHT(a.resource_uri_prefix, 1)" in rest_sql
    assert "|| '/' = a.resource_uri_prefix" in rest_sql
    assert not any("INSERT INTO entities" in sql for sql, _ in pool.executed)
    _assert_sql_placeholders_balanced(pool)

    # 3b. Non-admin space owner WITHOUT explicit restricted URI ACL MUST also be denied
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "alice", "has_write_acl": False},
            None,  # restricted URI write ACL denied even for space owner
        ]
    )
    with pytest.raises(PermissionError):
        await repo.upsert_entity(
            alice,
            EntityRecord(
                id="ent_rest_owner_denied",
                tenant_id="t_graph",
                space_id="team:eng",
                visibility=Visibility.RESTRICTED,
                user_id="alice",
                uri_path="mem://team/eng/finance/q1.md",
                name="Budget",
                canonical_name="budget",
            ),
        )
    assert not any("INSERT INTO entities" in sql for sql, _ in pool.executed)
    _assert_sql_placeholders_balanced(pool)

    # 3c. Unprivileged member on uninitialized space (space_row is None) MUST be denied RESTRICTED
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            None,  # space_row is None
            None,  # restricted URI write ACL denied
        ]
    )
    with pytest.raises(PermissionError):
        await repo.upsert_entity(
            alice,
            EntityRecord(
                id="ent_rest_uninit_denied",
                tenant_id="t_graph",
                space_id="team:uninit",
                visibility=Visibility.RESTRICTED,
                user_id="alice",
                uri_path="mem://team/uninit/finance/q1.md",
                name="Budget",
                canonical_name="budget",
            ),
        )
    assert not any("INSERT INTO entities" in sql for sql, _ in pool.executed)
    _assert_sql_placeholders_balanced(pool)

    # 4. Private entity ignores spoofed owner_scope, strips name/entity_type, succeeds without
    #    team write ACL, and uses atomic ON CONFLICT mention_count + 1 RETURNING *
    pool.executed.clear()
    priv_ent = EntityRecord(
        id="ent_priv_1",
        tenant_id="t_graph",
        space_id="team:eng",
        visibility=Visibility.PRIVATE,
        owner_scope="user:victim",
        user_id="alice",
        agent_id="agent_a",
        uri_path="mem://team/eng/private/note.md",
        name="  ProjectAuroraSecret  ",
        canonical_name="",
        entity_type="   ",
        mention_count=1,
        created_at=t0,
        updated_at=t0,
    )
    stored_priv = priv_ent.model_copy(
        update={
            "owner_scope": "user:alice",
            "name": "ProjectAuroraSecret",
            "canonical_name": "projectaurorasecret",
            "entity_type": "concept",
            "mention_count": 2,
        }
    )
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "boss", "has_write_acl": False},
            _fake_entity_row(stored_priv),
        ]
    )
    saved = await repo.upsert_entity(alice, priv_ent)
    assert saved.id == "ent_priv_1"
    assert saved.owner_scope == "user:alice"
    assert saved.name == "ProjectAuroraSecret"
    assert saved.canonical_name == "projectaurorasecret"
    assert saved.entity_type == "concept"
    assert saved.mention_count == 2
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_graph",))
    insert_sql, insert_params = pool.executed[2]
    assert "INSERT INTO entities" in insert_sql
    assert (
        "ON CONFLICT (tenant_id, space_id, visibility, owner_scope, canonical_name)" in insert_sql
    )
    assert "mention_count = entities.mention_count + 1" in insert_sql
    assert "RETURNING *" in insert_sql
    assert "user:alice" in insert_params
    assert "user:victim" not in insert_params
    assert "ProjectAuroraSecret" in insert_params
    assert "  ProjectAuroraSecret  " not in insert_params
    assert "concept" in insert_params
    assert "projectaurorasecret" in insert_params
    _assert_sql_placeholders_balanced(pool)

    # 5. Restricted entity with explicit URI write ACL normalizes leaf uri_path & owner_scope
    pool.executed.clear()
    rest_ent = EntityRecord(
        id="ent_rest_1",
        tenant_id="t_graph",
        space_id="team:eng",
        visibility=Visibility.RESTRICTED,
        owner_scope="uri:mem://team/eng/spoofed",
        user_id="alice",
        uri_path="mem://team/eng/finance/q1.md",
        name="  Q1 Forecast  ",
        canonical_name="Q1 Forecast",
        created_at=t0,
        updated_at=t0,
    )
    stored_rest = rest_ent.model_copy(
        update={
            "uri_path": "mem://team/eng/finance",
            "owner_scope": "uri:mem://team/eng/finance",
            "name": "Q1 Forecast",
            "canonical_name": "q1 forecast",
        }
    )
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "alice", "has_write_acl": True},
            {"ok": 1},  # explicit restricted URI write ACL granted
            _fake_entity_row(stored_rest),
        ]
    )
    saved_rest = await repo.upsert_entity(alice, rest_ent)
    assert saved_rest.uri_path == "mem://team/eng/finance"
    assert saved_rest.owner_scope == "uri:mem://team/eng/finance"
    rest_insert_params = pool.executed[3][1]
    assert "mem://team/eng/finance" in rest_insert_params
    assert "uri:mem://team/eng/finance" in rest_insert_params
    assert "uri:mem://team/eng/spoofed" not in rest_insert_params
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_upsert_memory_link_guards_and_greatest_upsert() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(
        tenant_id="t_link", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    t0 = datetime(2026, 8, 2, 10, 0, tzinfo=UTC)

    # Cross-tenant and self-loop rejected before SQL
    with pytest.raises(PermissionError):
        await repo.upsert_memory_link(
            alice,
            MemoryLink(
                id="lnk_xt",
                tenant_id="other",
                space_id="team:eng",
                from_memory_id="m1",
                to_memory_id="m2",
                link_type=LinkType.CAUSAL,
            ),
        )
    with pytest.raises(ValueError):
        await repo.upsert_memory_link(
            alice,
            MemoryLink(
                id="lnk_self",
                tenant_id="t_link",
                space_id="team:eng",
                from_memory_id="m1",
                to_memory_id="m1",
                link_type=LinkType.RELATED,
            ),
        )
    with pytest.raises(ValueError):
        await repo.upsert_memory_link(
            alice,
            MemoryLink(
                id="lnk_empty",
                tenant_id="t_link",
                space_id="team:eng",
                from_memory_id="",
                to_memory_id="m2",
                link_type=LinkType.RELATED,
            ),
        )
    assert pool.executed == []

    link = MemoryLink(
        id="lnk_1",
        tenant_id="t_link",
        space_id="team:eng",
        from_memory_id="m1",
        to_memory_id="m2",
        link_type=LinkType.CAUSAL,
        entity_id="",
        weight=0.85,
        created_at=t0,
    )
    pool.fetchone_queue.append(_fake_link_row(link))
    stored = await repo.upsert_memory_link(alice, link)
    assert stored.id == "lnk_1"
    assert stored.entity_id == ""
    assert stored.weight == pytest.approx(0.85)
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_link",))
    insert_sql, insert_params = pool.executed[1]
    normalized_insert_sql = " ".join(insert_sql.split())
    assert "INSERT INTO memory_links" in normalized_insert_sql
    assert (
        "ON CONFLICT ( tenant_id, space_id, from_memory_id, to_memory_id, link_type, entity_id )"
        in normalized_insert_sql
    )
    assert "GREATEST(memory_links.weight, EXCLUDED.weight)" in normalized_insert_sql
    assert "RETURNING *" in normalized_insert_sql
    assert "" in insert_params
    _assert_sql_placeholders_balanced(pool)

    # RLS InsufficientPrivilege translates to PermissionError
    def _raise_rls_link(sql: str, _params: Any) -> None:
        if "INSERT INTO memory_links" in sql:
            raise psycopg.errors.InsufficientPrivilege("rls violation")

    pool.on_execute = _raise_rls_link
    try:
        with pytest.raises(PermissionError):
            await repo.upsert_memory_link(alice, link)
    finally:
        pool.on_execute = None


async def test_postgres_find_recent_memories_for_entity_acl_bucket_and_jsonb() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    admin = RequestContext(
        tenant_id="t_find", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )
    t0 = datetime(2026, 8, 3, 10, 0, tzinfo=UTC)

    # Short-circuit on empty entity_id or non-positive limit
    assert await repo.find_recent_memories_for_entity(admin, "team:eng", "", limit=5) == []
    assert await repo.find_recent_memories_for_entity(admin, "team:eng", "ent_1", limit=0) == []
    assert pool.executed == []

    # Invisible entity (e.g., private entity blocked from admin via SQL ACL) returns []
    pool.fetchone_queue.append(None)
    assert await repo.find_recent_memories_for_entity(admin, "team:eng", "ent_priv") == []
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_find",))
    ent_sql, ent_params = pool.executed[1]
    assert "FROM entities e" in ent_sql
    assert "(e.visibility = 'private' AND e.user_id = %s)" in ent_sql
    assert "|| '/' = a.resource_uri_prefix" in ent_sql
    assert "boss" in ent_params
    _assert_sql_placeholders_balanced(pool)

    # Visible restricted entity filters memory_items by bucket, SQL ACL, links + jsonb entity_ids
    pool.executed.clear()
    rest_ent = EntityRecord(
        id="ent_fin",
        tenant_id="t_find",
        space_id="team:eng",
        visibility=Visibility.RESTRICTED,
        owner_scope="uri:mem://team/eng/finance",
        user_id="boss",
        uri_path="mem://team/eng/finance",
        name="Finance",
        canonical_name="finance",
        created_at=t0,
        updated_at=t0,
    )
    pool.fetchone_queue.append(_fake_entity_row(rest_ent))
    pool.fetchall_queue.append(
        [
            {"id": "m_sub_bucket", "uri_path": "mem://team/eng/finance/sub/nested.md"},
            {"id": "m_same_1", "uri_path": "mem://team/eng/finance/q1.md"},
            {"id": "m_same_2", "uri_path": "mem://team/eng/finance/q2.md"},
        ]
    )
    ids = await repo.find_recent_memories_for_entity(
        admin,
        "team:eng",
        "ent_fin",
        exclude_memory_id="m_self",
        limit=2,
    )
    assert ids == ["m_same_1", "m_same_2"]
    mem_sql, mem_params = pool.executed[2]
    assert "m.status = 'active' AND m.valid_to IS NULL" in mem_sql
    assert "m.visibility = %s" in mem_sql
    assert "m.id != %s" in mem_sql
    assert "FROM memory_links l" in mem_sql
    assert "jsonb_typeof(m.attrs_json -> 'entity_ids') = 'array'" in mem_sql
    assert "jsonb_array_elements_text(" in mem_sql
    assert "ORDER BY m.recorded_at DESC, m.id DESC" in mem_sql
    assert "restricted" in mem_params
    assert "m_self" in mem_params
    assert "ent_fin" in mem_params
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_expand_graph_neighbors_per_hop_sql_pushdown_and_weights() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    bob = RequestContext(
        tenant_id="t_exp", user_id="bob", agent_id="agent_b", roles=["member"]
    )
    t1 = datetime(2026, 8, 4, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 8, 4, 11, 0, tzinfo=UTC)
    as_of_dt = datetime(2026, 8, 4, 10, 30, tzinfo=UTC)

    # 1. Input validation & zero-SQL short-circuits
    for bad_hops in (-1, 3, True):
        with pytest.raises(ValueError):
            await repo.expand_graph_neighbors(bob, "team:eng", ["m1"], hops=bad_hops)
    assert await repo.expand_graph_neighbors(bob, "team:eng", ["m1"], hops=0) == []
    assert await repo.expand_graph_neighbors(bob, "team:eng", [], hops=1) == []
    assert await repo.expand_graph_neighbors(bob, "team:eng", ["m1"], hops=1, limit=0) == []
    assert (
        await repo.expand_graph_neighbors(
            bob, "team:eng", ["m1"], hops=1, filters=RecallFilters(fact_types=[])
        )
        == []
    )
    assert pool.executed == []

    # 2. Unauthorized/expired seeds short-circuit before touching memory_links
    pool.fetchall_queue.append([])  # authorized seed query returns empty
    assert await repo.expand_graph_neighbors(bob, "team:eng", ["m_priv_alice"], hops=2) == []
    assert len(pool.executed) == 2  # set_config + seed verification only
    assert "FROM memory_items m" in pool.executed[1][0]
    assert "(m.visibility = 'private' AND m.user_id = %s)" in pool.executed[1][0]
    _assert_sql_placeholders_balanced(pool)

    # 3. Empty hop-1 (e.g. blocked bridge node) MUST NOT execute hop-2 query
    pool.executed.clear()
    pool.fetchall_queue.extend(
        [
            [{"id": "m_seed"}],  # seed authorized
            [],  # hop-1 returns nothing (bridge blocked by SQL ACL / as_of)
        ]
    )
    assert await repo.expand_graph_neighbors(bob, "team:eng", ["m_seed"], hops=2) == []
    assert len(pool.executed) == 3  # set_config + seed + hop1 ONLY (no hop2!)
    _assert_sql_placeholders_balanced(pool)

    # 4. Full 2-hop expansion with SQL ACL, as_of, boundary-safe uri_prefix, RecallFilters,
    #    parallel-edge max weight, hop-2 min(parent_weight, edge_weight), and sorting
    pool.executed.clear()
    m_h1_low = MemoryItem(
        id="m_h1_low",
        tenant_id="t_exp",
        space_id="team:eng",
        user_id="bob",
        visibility=Visibility.TEAM,
        uri_path="mem://team/eng/sec_1/a.md",
        fact_type=FactType.WORLD,
        text="Hop1 lower weight",
        recorded_at=t2,
    )
    m_h1_high = MemoryItem(
        id="m_h1_high",
        tenant_id="t_exp",
        space_id="team:eng",
        user_id="bob",
        visibility=Visibility.TEAM,
        uri_path="mem://team/eng/sec_1/b.md",
        fact_type=FactType.WORLD,
        text="Hop1 higher weight",
        recorded_at=t1,
    )
    m_h2 = MemoryItem(
        id="m_h2",
        tenant_id="t_exp",
        space_id="team:eng",
        user_id="bob",
        visibility=Visibility.TEAM,
        uri_path="mem://team/eng/sec_1/c.md",
        fact_type=FactType.WORLD,
        text="Hop2 reachable via both hop1 nodes",
        recorded_at=t2,
    )
    pool.fetchall_queue.extend(
        [
            [{"id": "m_seed"}],  # seed verification
            [
                {**_fake_item_row(m_h1_low), "_edge_weight": 0.4},
                {**_fake_item_row(m_h1_high), "_edge_weight": 0.5},
                {**_fake_item_row(m_h1_high), "_edge_weight": 0.8},  # parallel edge wins max
            ],  # hop-1 rows
            [
                {**_fake_item_row(m_h2), "_edge_weight": 0.9, "_parent_id": "m_h1_low"},
                {**_fake_item_row(m_h2), "_edge_weight": 0.7, "_parent_id": "m_h1_high"},
            ],  # hop-2 rows: max(min(0.4, 0.9), min(0.8, 0.7)) == 0.7
            [],  # provenance hydration
        ]
    )
    filters = RecallFilters(fact_types=[FactType.WORLD], min_confidence=0.5)
    neighbors = await repo.expand_graph_neighbors(
        bob,
        "team:eng",
        ["m_seed"],
        hops=2,
        as_of=as_of_dt,
        uri_prefix="mem://team/eng/sec_1",
        filters=filters,
        limit=10,
    )
    assert [(it.id, hop, round(w, 4)) for it, hop, w in neighbors] == [
        ("m_h1_high", 1, 0.8),
        ("m_h1_low", 1, 0.4),
        ("m_h2", 2, 0.7),
    ]
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_exp",))
    hop1_sql, hop1_params = pool.executed[2]
    hop2_sql, hop2_params = pool.executed[3]
    for hop_sql, hop_params in ((hop1_sql, hop1_params), (hop2_sql, hop2_params)):
        assert "FROM memory_links l" in hop_sql
        assert "JOIN memory_items m" in hop_sql
        assert "FROM entities e" in hop_sql
        assert "(e.visibility = 'private' AND e.user_id = %s)" in hop_sql
        assert "(m.visibility = 'private' AND m.user_id = %s)" in hop_sql
        assert "m.status != 'deleted' AND m.valid_from <= %s" in hop_sql
        assert "m.fact_type = ANY(%s)" in hop_sql
        assert "m.confidence >= %s" in hop_sql
        assert "mem://team/eng/sec_1/" in hop_params  # boundary-safe trailing slash
    # Hop-2 expands ONLY from authorized hop-1 IDs and excludes seed + hop-1 IDs
    assert set(hop2_params[0]) == {"m_h1_low", "m_h1_high"}
    assert set(hop2_params[4]) == {"m_seed", "m_h1_low", "m_h1_high"}
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_query_graph_entity_acl_bitemporal_and_subgraph() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    admin = RequestContext(
        tenant_id="t_qg", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )
    t1 = datetime(2026, 8, 5, 10, 0, tzinfo=UTC)
    as_of_dt = datetime(2026, 8, 5, 12, 0, tzinfo=UTC)

    # 1. Invalid hops/limit raise ValueError; empty normalized entity_name returns empty without SQL
    for bad_hops in (-1, 3, True):
        with pytest.raises(ValueError):
            await repo.query_graph(admin, "team:eng", hops=bad_hops)
    with pytest.raises(ValueError):
        await repo.query_graph(admin, "team:eng", limit=0)
    assert await repo.query_graph(admin, "team:eng", entity_name="!!!") == ([], [], [])
    assert pool.executed == []

    # 2. Admin querying a private entity name hits SQL ACL on entities blocking admin -> empty
    pool.fetchall_queue.append([])
    assert await repo.query_graph(admin, "team:eng", entity_name="ProjectAuroraSecret") == (
        [],
        [],
        [],
    )
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_qg",))
    ent_sql, ent_params = pool.executed[1]
    assert "FROM entities e" in ent_sql
    assert "(e.visibility = 'private' AND e.user_id = %s)" in ent_sql
    assert "projectaurorasecret" in ent_params
    assert "boss" in ent_params
    _assert_sql_placeholders_balanced(pool)

    # 3. Query by memory_id with hops=1 and as_of returns authorized nodes, links, and entities
    pool.executed.clear()
    m1 = MemoryItem(
        id="m_qg_1",
        tenant_id="t_qg",
        space_id="team:eng",
        user_id="boss",
        visibility=Visibility.TEAM,
        uri_path="mem://team/eng/a.md",
        text="Seed node",
        attrs={"entity_ids": ["ent_shared"]},
        recorded_at=t1,
    )
    m2 = MemoryItem(
        id="m_qg_2",
        tenant_id="t_qg",
        space_id="team:eng",
        user_id="boss",
        visibility=Visibility.TEAM,
        uri_path="mem://team/eng/b.md",
        text="Neighbor node",
        attrs={},
        recorded_at=t1,
    )
    link_12 = MemoryLink(
        id="lnk_qg_1",
        tenant_id="t_qg",
        space_id="team:eng",
        from_memory_id="m_qg_1",
        to_memory_id="m_qg_2",
        link_type=LinkType.ENTITY_COOCCURRENCE,
        entity_id="ent_shared",
        weight=1.0,
        created_at=t1,
    )
    ent_shared = EntityRecord(
        id="ent_shared",
        tenant_id="t_qg",
        space_id="team:eng",
        visibility=Visibility.TEAM,
        owner_scope="team",
        user_id="boss",
        name="MemoHub",
        canonical_name="memohub",
        created_at=t1,
        updated_at=t1,
    )
    pool.fetchone_queue.append(_fake_item_row(m1))  # seed memory lookup
    pool.fetchall_queue.extend(
        [
            [{**_fake_item_row(m2), "_edge_weight": 1.0}],  # hop-1 neighbor
            [_fake_link_row(link_12)],  # links between authorized nodes
            [_fake_entity_row(ent_shared)],  # referenced authorized entities
            [],  # provenance hydration
        ]
    )
    entities, links, nodes = await repo.query_graph(
        admin, "team:eng", memory_id="m_qg_1", hops=1, as_of=as_of_dt, limit=20
    )
    assert [e.id for e in entities] == ["ent_shared"]
    assert [lnk.id for lnk in links] == ["lnk_qg_1"]
    assert [n.id for n in nodes] == ["m_qg_1", "m_qg_2"]
    links_sql = pool.executed[3][0]
    assert "l.from_memory_id = ANY(%s)" in links_sql
    assert "l.to_memory_id = ANY(%s)" in links_sql
    assert "FROM entities e" in links_sql
    _assert_sql_placeholders_balanced(pool)

    # 4. Space-wide query (entity_name=None, memory_id=None, hops=0) fetches recent nodes + entities
    pool.executed.clear()
    pool.fetchall_queue.extend(
        [
            [_fake_item_row(m1)],  # recent authorized memories
            [_fake_entity_row(ent_shared)],  # space authorized entities
            [],  # links between node_ids
            [],  # provenance hydration
        ]
    )
    all_ents, all_links, all_nodes = await repo.query_graph(admin, "team:eng", hops=0, limit=10)
    assert [e.id for e in all_ents] == ["ent_shared"]
    assert all_links == []
    assert [n.id for n in all_nodes] == ["m_qg_1"]
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_cascade_erase_subject_11_table_links_and_orphan_entities() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    admin = RequestContext(
        tenant_id="t_erase11", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )
    pool.fetchone_queue.append({"kind": "team", "owner_id": "boss"})
    pool.next_rowcount = 3
    counts = await repo.cascade_erase_subject(admin, "team:eng", "alice")
    assert counts["memory_links"] == 3
    assert counts["entities"] == 3
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_erase11",))

    delete_sqls = [sql for sql, _ in pool.executed if "DELETE FROM" in sql]
    links_idx = next(i for i, s in enumerate(delete_sqls) if "DELETE FROM memory_links" in s)
    items_idx = next(i for i, s in enumerate(delete_sqls) if "DELETE FROM memory_items" in s)
    entities_idx = next(i for i, s in enumerate(delete_sqls) if "DELETE FROM entities" in s)
    assert links_idx < items_idx < entities_idx
    assert "OR entity_id IN (" in delete_sqls[links_idx]
    assert "visibility = 'private'" in delete_sqls[links_idx]
    assert "visibility = 'private' AND user_id = %s" in delete_sqls[entities_idx]
    assert "FROM memory_links l" in delete_sqls[entities_idx]
    assert "jsonb_array_elements_text(" in delete_sqls[entities_idx]
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_list_active_l1_for_dream_4tier_write_acl_and_ordering() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(
        tenant_id="t_dream", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    t1 = datetime(2026, 9, 1, 10, 0, tzinfo=UTC)

    for bad_limit in (0, -5, True):
        with pytest.raises(ValueError):
            await repo.list_active_l1_for_dream(alice, "team:eng", limit=bad_limit)
    assert pool.executed == []

    fact = MemoryItem(
        id="m_l1_1",
        tenant_id="t_dream",
        space_id="team:eng",
        user_id="alice",
        agent_id="agent_a",
        visibility=Visibility.TEAM,
        uri_path="mem://team/eng/world/m1.md",
        layer=MemoryLayer.L1_FACT,
        text="团队使用 PostgreSQL 16 + pgvector",
        content_hash="h_l1_1",
        recorded_at=t1,
    )
    pool.fetchall_queue.extend(
        [
            [_fake_item_row(fact)],
            [{"memory_id": "m_l1_1", "source_id": "src_l1_1"}],
        ]
    )
    items = await repo.list_active_l1_for_dream(
        alice, "team:eng", visibility=Visibility.TEAM, limit=50
    )
    assert [it.id for it in items] == ["m_l1_1"]
    assert items[0].source_ids == ["src_l1_1"]
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_dream",))
    sql, params = pool.executed[1]
    assert "m.layer = 'L1_fact'" in sql
    assert "m.status = 'active'" in sql
    assert "m.valid_to IS NULL" in sql
    assert "m.visibility = %s" in sql
    assert "(m.visibility = 'private' AND m.user_id = %s)" in sql
    assert "(m.visibility = 'agent' AND m.agent_id = %s)" in sql
    assert "a.permission IN ('write', 'admin')" in sql
    assert "sp.kind = 'personal'" in sql
    assert "NOT EXISTS (" in sql
    assert "LEFT(m.space_id, 9) = 'personal:'" in sql
    assert "m.space_id = 'personal'" not in sql
    assert "RIGHT(a.resource_uri_prefix, 1)" in sql
    assert "a.resource_uri_prefix || '/'" in sql
    assert "ORDER BY m.recorded_at DESC, m.id ASC" in sql
    assert "LIMIT %s" in sql
    assert "team" in params
    assert params[-1] == 50
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_update_memory_decay_weights_validation_acl_and_no_version_bump() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(
        tenant_id="t_decay", user_id="alice", agent_id="agent_a", roles=["member"]
    )

    assert await repo.update_memory_decay_weights(alice, "team:eng", {}) == 0
    for bad_weights in (
        {"m1": 0.0},
        {"m1": -0.2},
        {"m1": 1.01},
        {"m1": float("nan")},
        {"m1": float("inf")},
        {"m1": True},
        {"": 0.5},
    ):
        with pytest.raises(ValueError):
            await repo.update_memory_decay_weights(alice, "team:eng", bad_weights)  # type: ignore[arg-type]
    assert pool.executed == []

    pool.next_rowcount = 1
    updated = await repo.update_memory_decay_weights(
        alice, "team:eng", {"m2": 0.5, "m1": 0.7071}
    )
    assert updated == 2
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_decay",))
    assert pool.tx_events == ["begin", "commit"]
    # Deterministic sorted ID order: m1 then m2
    sql1, params1 = pool.executed[1]
    sql2, params2 = pool.executed[2]
    assert params1[0] == pytest.approx(0.7071) and params1[3] == "m1"
    assert params2[0] == pytest.approx(0.5) and params2[3] == "m2"
    for sql in (sql1, sql2):
        assert "UPDATE memory_items AS m" in sql
        assert "jsonb_set(" in sql
        assert "COALESCE(attrs_json, '{}'::jsonb)" in sql
        assert "'{decay_weight}'" in sql
        assert "to_jsonb(%s::double precision)" in sql
        assert "m.status = 'active'" in sql
        assert "m.valid_to IS NULL" in sql
        assert "a.permission IN ('write', 'admin')" in sql
        assert "version =" not in sql
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_commit_dream_observation_for_share_lock_supersede_and_guards() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(
        tenant_id="t_dream", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    t1 = datetime(2026, 9, 2, 10, 0, tzinfo=UTC)

    obs_team = MemoryItem(
        id="obs_team_1",
        tenant_id="t_dream",
        space_id="team:eng",
        user_id="alice",
        agent_id="agent_a",
        visibility=Visibility.TEAM,
        uri_path="mem://team/eng/observations/obs_team_1.md",
        layer=MemoryLayer.L2_OBSERVATION,
        fact_type=FactType.WORLD,
        text="团队长期坚持 PostgreSQL 16 与双模测试门禁",
        summary_l0="PostgreSQL 16 双模规范",
        recorded_at=t1,
    )

    # 1. Pre-transaction guards fail fast with zero SQL
    with pytest.raises(PermissionError):
        await repo.commit_dream_observation(
            alice,
            obs_team.model_copy(update={"tenant_id": "other_t"}),
            [1.0, 0.0, 0.0, 0.0],
            bucket_scope="team",
            expected_parent_versions={"p1": 1},
            parent_source_pairs=[],
        )
    with pytest.raises(ValueError):
        await repo.commit_dream_observation(
            alice,
            obs_team.model_copy(update={"layer": MemoryLayer.L1_FACT}),
            [1.0, 0.0, 0.0, 0.0],
            bucket_scope="team",
            expected_parent_versions={"p1": 1},
            parent_source_pairs=[],
        )
    with pytest.raises(ValueError):
        await repo.commit_dream_observation(
            alice,
            obs_team,
            [1.0, 0.0],  # wrong embedding dim
            bucket_scope="team",
            expected_parent_versions={"p1": 1},
            parent_source_pairs=[],
        )
    with pytest.raises(ValueError):
        await repo.commit_dream_observation(
            alice,
            obs_team,
            [1.0, 0.0, 0.0, 0.0],
            bucket_scope="team",
            expected_parent_versions={},
            parent_source_pairs=[],
        )
    for bad_scope in ("user:alice", ""):
        with pytest.raises(PermissionError, match="bucket_scope mismatch"):
            await repo.commit_dream_observation(
                alice,
                obs_team,
                [1.0, 0.0, 0.0, 0.0],
                bucket_scope=bad_scope,
                expected_parent_versions={"p1": 1},
                parent_source_pairs=[],
            )
    with pytest.raises(PermissionError):
        await repo.commit_dream_observation(
            alice,
            obs_team.model_copy(update={"visibility": Visibility.PRIVATE, "user_id": "bob"}),
            [1.0, 0.0, 0.0, 0.0],
            bucket_scope="user:bob",
            expected_parent_versions={"p1": 1},
            parent_source_pairs=[],
        )
    with pytest.raises(PermissionError):
        await repo.commit_dream_observation(
            alice,
            obs_team.model_copy(update={"visibility": Visibility.AGENT, "agent_id": "agent_b"}),
            [1.0, 0.0, 0.0, 0.0],
            bucket_scope="agent:agent_b",
            expected_parent_versions={"p1": 1},
            parent_source_pairs=[],
        )
    assert pool.executed == []

    # 2. Happy path: advisory lock -> write ACL -> FOR SHARE -> supersede prior obs ->
    #    insert L2_observation, deduped memory_provenance, memory_links, memory_revisions
    persisted_obs = obs_team.model_copy(
        update={
            "attrs": {"bucket_scope": "team", "parent_memory_ids": ["p1", "p2"]},
            "content_hash": "computed_h",
        }
    )
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "boss", "has_write_acl": True},  # space write row
            _fake_item_row(persisted_obs),  # INSERT INTO memory_items RETURNING *
        ]
    )
    pool.fetchall_queue.extend(
        [
            [
                {
                    "id": "p1",
                    "version": 1,
                    "status": "active",
                    "valid_to": None,
                    "visibility": "team",
                    "user_id": "alice",
                    "agent_id": "agent_a",
                    "uri_path": "mem://team/eng/world/p1.md",
                },
                {
                    "id": "p2",
                    "version": 2,
                    "status": "active",
                    "valid_to": None,
                    "visibility": "team",
                    "user_id": "bob",
                    "agent_id": "agent_b",
                    "uri_path": "mem://team/eng/world/p2.md",
                },
            ],  # SELECT ... FOR SHARE
            [
                {
                    "id": "obs_old_1",
                    "status": "active",
                    "valid_to": None,
                    "version": 1,
                }
            ],  # active prior L2_observation in same bucket
        ]
    )
    committed = await repo.commit_dream_observation(
        alice,
        obs_team,
        [1.0, 0.0, 0.0, 0.0],
        bucket_scope="team",
        expected_parent_versions={"p2": 2, "p1": 1},
        parent_source_pairs=[("p1", "src_shared"), ("p2", "src_shared"), ("p2", "")],
        supersede_existing_in_bucket=True,
    )
    assert committed is not None
    assert committed.id == "obs_team_1"
    assert committed.attrs["bucket_scope"] == "team"
    assert committed.attrs["parent_memory_ids"] == ["p1", "p2"]
    assert committed.source_ids == ["src_shared"]
    assert pool.tx_events == ["begin", "commit"]

    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_dream",))
    assert pool.executed[1] == (
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        ("dream:t_dream:team:eng:team:team",),
    )
    # Lock key must be psycopg3 TEXT-dumpable
    assert (
        len(Transformer().dump_sequence(list(pool.executed[1][1]), [PyFormat.TEXT])) == 1
    )
    for_share_sql, for_share_params = pool.executed[3]
    assert "FOR SHARE" in for_share_sql
    assert "id = ANY(%s)" in for_share_sql
    assert for_share_params == ("t_dream", "team:eng", ["p1", "p2"])

    sqls = [sql for sql, _ in pool.executed]
    assert any(
        "attrs_json ->> 'bucket_scope' = %s" in s and "layer = 'L2_observation'" in s
        for s in sqls
    )
    assert any(
        "UPDATE memory_items" in s
        and "status = 'invalidated'" in s
        and "version = version + 1" in s
        for s in sqls
    )
    sup_rev_calls = [
        params
        for sql, params in pool.executed
        if "INSERT INTO memory_revisions" in sql and "dream_superseded" in params
    ]
    assert len(sup_rev_calls) == 1
    assert sup_rev_calls[0][3] == "invalidate"
    assert sup_rev_calls[0][4] == "dream_superseded"

    insert_obs_calls = [
        (sql, params)
        for sql, params in pool.executed
        if "INSERT INTO memory_items" in sql
    ]
    assert len(insert_obs_calls) == 1
    insert_obs_params = insert_obs_calls[0][1]
    assert any(isinstance(p, Vector) for p in insert_obs_params)
    assert any(
        isinstance(p, Jsonb)
        and p.obj.get("bucket_scope") == "team"
        and p.obj.get("parent_memory_ids") == ["p1", "p2"]
        for p in insert_obs_params
    )

    prov_calls = [
        (sql, params)
        for sql, params in pool.executed
        if "INSERT INTO memory_provenance" in sql
    ]
    assert len(prov_calls) == 1  # deduplicated src_shared, skipped empty ""
    assert "ON CONFLICT (memory_id, source_id) DO NOTHING" in prov_calls[0][0]
    assert prov_calls[0][1][2] == "src_shared"
    assert prov_calls[0][1][3] == "p1"

    link_calls = [
        (sql, params)
        for sql, params in pool.executed
        if "INSERT INTO memory_links" in sql
    ]
    assert len(link_calls) == 2
    assert {params[4] for _, params in link_calls} == {"p1", "p2"}
    assert all(params[5] == "related" and params[6] == "" for _, params in link_calls)

    consolidate_rev_calls = [
        params
        for sql, params in pool.executed
        if "INSERT INTO memory_revisions" in sql and "dream_consolidate" in params
    ]
    assert len(consolidate_rev_calls) == 1
    assert consolidate_rev_calls[0][4] == "dream_consolidation"
    _assert_sql_placeholders_balanced(pool)

    # 3. Parent version drift / invalidation / missing row aborts cleanly returning None
    for drift_label, drifted_rows in (
        (
            "version_bumped",
            [
                {
                    "id": "p1",
                    "version": 2,  # expected 1!
                    "status": "active",
                    "valid_to": None,
                    "visibility": "team",
                    "user_id": "alice",
                    "agent_id": "agent_a",
                    "uri_path": "mem://team/eng/world/p1.md",
                }
            ],
        ),
        (
            "invalidated",
            [
                {
                    "id": "p1",
                    "version": 1,
                    "status": "invalidated",
                    "valid_to": t1,
                    "visibility": "team",
                    "user_id": "alice",
                    "agent_id": "agent_a",
                    "uri_path": "mem://team/eng/world/p1.md",
                }
            ],
        ),
        ("erased_missing", []),
    ):
        pool.executed.clear()
        pool.fetchone_queue.append({"kind": "team", "owner_id": "boss", "has_write_acl": True})
        pool.fetchall_queue.append(drifted_rows)
        aborted = await repo.commit_dream_observation(
            alice,
            obs_team,
            [1.0, 0.0, 0.0, 0.0],
            bucket_scope="team",
            expected_parent_versions={"p1": 1},
            parent_source_pairs=[("p1", "s1")],
        )
        assert aborted is None, drift_label
        assert not any(
            sql.lstrip().startswith(("INSERT", "UPDATE")) for sql, _ in pool.executed
        ), drift_label
        _assert_sql_placeholders_balanced(pool)

    # 4. Cross-bucket parent raises PermissionError and rolls back without writes
    pool.executed.clear()
    pool.tx_events.clear()
    pool.fetchone_queue.append({"kind": "team", "owner_id": "boss", "has_write_acl": True})
    pool.fetchall_queue.append(
        [
            {
                "id": "p_priv",
                "version": 1,
                "status": "active",
                "valid_to": None,
                "visibility": "private",
                "user_id": "alice",
                "agent_id": "agent_a",
                "uri_path": "mem://private/alice/p.md",
            }
        ]
    )
    with pytest.raises(PermissionError, match="Cross-bucket consolidation forbidden"):
        await repo.commit_dream_observation(
            alice,
            obs_team,
            [1.0, 0.0, 0.0, 0.0],
            bucket_scope="team",
            expected_parent_versions={"p_priv": 1},
            parent_source_pairs=[],
        )
    assert pool.tx_events == ["begin", "rollback"]
    assert not any(sql.lstrip().startswith(("INSERT", "UPDATE")) for sql, _ in pool.executed)
    _assert_sql_placeholders_balanced(pool)

    # 5. Restricted write ACL: ZERO exemption for non-admin space owner or space_row is None
    obs_restricted = obs_team.model_copy(
        update={
            "id": "obs_rest_1",
            "visibility": Visibility.RESTRICTED,
            "uri_path": "mem://team/eng/sec/observations/obs_rest_1.md",
        }
    )
    for space_row_case in (
        {"kind": "team", "owner_id": "alice", "has_write_acl": False},  # non-admin space owner!
        None,  # uninitialized space!
    ):
        pool.executed.clear()
        pool.tx_events.clear()
        pool.fetchone_queue.extend([space_row_case, None])  # space_row + denied memory_acl
        with pytest.raises(PermissionError, match="Write ACL denied"):
            await repo.commit_dream_observation(
                alice,
                obs_restricted,
                [1.0, 0.0, 0.0, 0.0],
                bucket_scope="uri:mem://team/eng/sec",
                expected_parent_versions={"p_sec": 1},
                parent_source_pairs=[],
            )
        assert pool.tx_events == ["begin", "rollback"]
        assert any("FROM memory_acl a" in sql for sql, _ in pool.executed)
        assert not any("FOR SHARE" in sql for sql, _ in pool.executed)
        _assert_sql_placeholders_balanced(pool)

    # 5b. Restricted observation with explicit write ACL strips /observations to match parent bucket
    pool.executed.clear()
    persisted_rest = obs_restricted.model_copy(
        update={
            "attrs": {
                "bucket_scope": "uri:mem://team/eng/sec",
                "parent_memory_ids": ["p_sec"],
            },
            "content_hash": "h_rest",
        }
    )
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "boss", "has_write_acl": True},
            {"ok": 1},  # explicit restricted memory_acl write grant
            _fake_item_row(persisted_rest),
        ]
    )
    pool.fetchall_queue.extend(
        [
            [
                {
                    "id": "p_sec",
                    "version": 1,
                    "status": "active",
                    "valid_to": None,
                    "visibility": "restricted",
                    "user_id": "alice",
                    "agent_id": "agent_a",
                    "uri_path": "mem://team/eng/sec/secret1.md",
                }
            ],
            [],  # no prior active observation
        ]
    )
    committed_rest = await repo.commit_dream_observation(
        alice,
        obs_restricted,
        [1.0, 0.0, 0.0, 0.0],
        bucket_scope="uri:mem://team/eng/sec",
        expected_parent_versions={"p_sec": 1},
        parent_source_pairs=[("p_sec", "src_sec")],
    )
    assert committed_rest is not None
    assert committed_rest.attrs["bucket_scope"] == "uri:mem://team/eng/sec"
    assert pool.executed[1] == (
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        ("dream:t_dream:team:eng:restricted:uri:mem://team/eng/sec",),
    )
    _assert_sql_placeholders_balanced(pool)

    # 6. Critical #1: SpaceRecord(id="personal:shared", kind=TEAM) allows authorized grantee;
    #    SpaceRecord(id="personal", kind=TEAM) denies unauthorized caller.
    pool.executed.clear()
    obs_ps = obs_team.model_copy(
        update={
            "id": "obs_ps_ok",
            "space_id": "personal:shared",
            "uri_path": "mem://team/personal/shared/observations/obs_ps_ok.md",
        }
    )
    persisted_ps = obs_ps.model_copy(
        update={"attrs": {"bucket_scope": "team", "parent_memory_ids": ["p_ps"]}}
    )
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "boss", "has_write_acl": True},
            _fake_item_row(persisted_ps),
        ]
    )
    pool.fetchall_queue.extend(
        [
            [
                {
                    "id": "p_ps",
                    "version": 1,
                    "status": "active",
                    "valid_to": None,
                    "visibility": "team",
                    "user_id": "boss",
                    "agent_id": "agent_a",
                    "uri_path": "mem://team/personal/shared/p.md",
                }
            ],
            [],
        ]
    )
    committed_ps = await repo.commit_dream_observation(
        alice,
        obs_ps,
        [1.0, 0.0, 0.0, 0.0],
        bucket_scope="team",
        expected_parent_versions={"p_ps": 1},
        parent_source_pairs=[],
    )
    assert committed_ps is not None and committed_ps.id == "obs_ps_ok"
    _assert_sql_placeholders_balanced(pool)

    pool.executed.clear()
    pool.fetchone_queue.append({"kind": "team", "owner_id": "boss", "has_write_acl": False})
    with pytest.raises(PermissionError, match="write ACL denied"):
        await repo.commit_dream_observation(
            alice,
            obs_team.model_copy(
                update={
                    "id": "obs_personal_team_denied",
                    "space_id": "personal",
                    "uri_path": "mem://team/personal/observations/obs_personal_team_denied.md",
                }
            ),
            [1.0, 0.0, 0.0, 0.0],
            bucket_scope="team",
            expected_parent_versions={"p1": 1},
            parent_source_pairs=[],
        )
    _assert_sql_placeholders_balanced(pool)

    # 7. Important #2: find_active_by_hash filters strictly to L1_fact in PG SQL
    pool.executed.clear()
    pool.fetchone_queue.append(None)
    assert await repo.find_active_by_hash(alice, "team:eng", "alice", "h_obs_1") is None
    hash_sql, _ = pool.executed[1]
    assert "m.layer = 'L1_fact'" in hash_sql
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_list_active_spaces_for_dream_rls_and_acl_sql() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(
        tenant_id="t_spaces", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    t1 = datetime(2026, 9, 3, 10, 0, tzinfo=UTC)

    for bad_limit in (0, -1, True):
        with pytest.raises(ValueError):
            await repo.list_active_spaces_for_dream(alice, limit=bad_limit)
    assert pool.executed == []

    pool.fetchall_queue.append(
        [
            {
                "id": "personal:alice",
                "tenant_id": "t_spaces",
                "kind": "personal",
                "owner_id": "alice",
                "default_visibility": "private",
                "config_json": {},
                "created_at": t1,
            },
            {
                "id": "team:eng",
                "tenant_id": "t_spaces",
                "kind": "team",
                "owner_id": "boss",
                "default_visibility": "team",
                "config_json": {},
                "created_at": t1,
            },
        ]
    )
    spaces = await repo.list_active_spaces_for_dream(alice, limit=25)
    assert [sp.id for sp in spaces] == ["personal:alice", "team:eng"]
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_spaces",))
    sql, params = pool.executed[1]
    assert "FROM spaces sp" in sql
    assert "sp.tenant_id = %s" in sql
    assert "(sp.kind = 'personal' AND sp.owner_id = %s)" in sql
    assert "sp.kind != 'personal'" in sql
    assert "a.permission IN ('write', 'admin')" in sql
    assert "ORDER BY sp.created_at DESC, sp.id ASC" in sql
    assert params == ("t_spaces", "alice", 0, "alice", "alice", 25)
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_recall_filters_layers_sql_pushdown_in_hybrid_and_graph() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(
        tenant_id="t_layers", user_id="alice", agent_id="agent_a", roles=["member"]
    )

    # 1. Empty layers list short-circuits with zero SQL
    assert (
        await repo.hybrid_search(
            alice,
            "team:eng",
            "PostgreSQL",
            [1.0, 0.0, 0.0, 0.0],
            filters=RecallFilters(layers=[]),
        )
        == []
    )
    assert (
        await repo.expand_graph_neighbors(
            alice,
            "team:eng",
            ["m_seed"],
            hops=1,
            filters=RecallFilters(layers=[]),
        )
        == []
    )
    assert pool.executed == []

    # 2. hybrid_search pushes m.layer = ANY(%s) into BOTH vec and FTS queries
    pool.fetchall_queue.extend([[], []])
    await repo.hybrid_search(
        alice,
        "team:eng",
        "PostgreSQL 架构",
        [1.0, 0.0, 0.0, 0.0],
        filters=RecallFilters(layers=[MemoryLayer.L2_OBSERVATION]),
    )
    for idx in (1, 2):
        sql, params = pool.executed[idx]
        assert "m.layer = ANY(%s)" in sql
        assert ["L2_observation"] in params
    _assert_sql_placeholders_balanced(pool)

    # 3. expand_graph_neighbors pushes m.layer = ANY(%s) into hop-1 query
    pool.executed.clear()
    pool.fetchall_queue.extend([[{"id": "m_seed"}], []])
    await repo.expand_graph_neighbors(
        alice,
        "team:eng",
        ["m_seed"],
        hops=1,
        filters=RecallFilters(layers=[MemoryLayer.L2_OBSERVATION]),
    )
    hop1_sql, hop1_params = pool.executed[2]
    assert "m.layer = ANY(%s)" in hop1_sql
    assert ["L2_observation"] in hop1_params
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_cascade_erase_subject_derived_l2_observation_closure() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    admin = RequestContext(
        tenant_id="t_erase_obs", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )

    # 1. Space-scoped erasure merges source-linked & transitive derived L2_observations
    pool.fetchone_queue.append({"kind": "team", "owner_id": "boss"})
    pool.fetchall_queue.extend(
        [
            [{"id": "m_alice_1"}],  # initial subject memory_items
            [{"id": "obs_src_only"}],  # derived L2_observation citing Alice's memory_sources
            [{"id": "obs_team_bob"}],  # wave 1: citing m_alice_1 or obs_src_only
            [{"id": "obs_chained_v2"}],  # wave 2: transitive observation citing obs_team_bob
            [],  # wave 3: termination
        ]
    )
    pool.next_rowcount = 4
    counts = await repo.cascade_erase_subject(admin, "team:eng", "alice")
    assert counts["items"] == 4
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_erase_obs",))

    derived_select_calls = [
        (sql, params)
        for sql, params in pool.executed
        if "m.layer = 'L2_observation'" in sql
    ]
    assert len(derived_select_calls) == 4  # 1 source-linked + 3 transitive frontier waves
    src_derived_sql, src_derived_params = derived_select_calls[0]
    assert "JOIN memory_sources s" in src_derived_sql
    assert "s.subject_id = %s" in src_derived_sql
    assert "jsonb_typeof(m.attrs_json -> 'derived_from_subjects') = 'array'" in src_derived_sql
    assert src_derived_params == ["t_erase_obs", "team:eng", "alice", "team:eng", "alice"]

    derived_sql, derived_params = derived_select_calls[1]
    assert "p.parent_memory_id = ANY(%s)" in derived_sql
    assert "jsonb_typeof(m.attrs_json -> 'parent_memory_ids') = 'array'" in derived_sql
    assert "jsonb_array_elements_text(" in derived_sql
    assert "je.val = ANY(%s)" in derived_sql
    assert derived_params == [
        "t_erase_obs",
        "team:eng",
        ["m_alice_1", "obs_src_only"],
        ["m_alice_1", "obs_src_only"],
    ]

    expected_erased = ["m_alice_1", "obs_src_only", "obs_team_bob", "obs_chained_v2"]
    for table in ("memory_provenance", "memory_revisions", "memory_links", "memory_items"):
        matching = [
            (sql, params)
            for sql, params in pool.executed
            if f"DELETE FROM {table}" in sql
        ]
        assert len(matching) == 1, table
        del_sql, del_params = matching[0]
        assert expected_erased in del_params, f"{table} missing derived obs ID"
        if table == "memory_items":
            assert "(user_id = %s OR id = ANY(%s))" in del_sql
    _assert_sql_placeholders_balanced(pool)

    # 2. Source-only erasure when initial own_mem_rows is EMPTY still wipes derived L2_observation
    pool.executed.clear()
    pool.fetchone_queue.append({"kind": "team", "owner_id": "boss"})
    pool.fetchall_queue.extend(
        [
            [],  # 0 own memory_items for Alice
            [{"id": "obs_from_dedup_src"}],  # seeded from Alice's memory_sources!
            [],  # frontier wave termination
        ]
    )
    pool.next_rowcount = 1
    src_only_counts = await repo.cascade_erase_subject(admin, "team:eng", "alice")
    assert src_only_counts["items"] == 1
    item_del_params = next(
        params for sql, params in pool.executed if "DELETE FROM memory_items" in sql
    )
    assert ["obs_from_dedup_src"] in item_del_params
    _assert_sql_placeholders_balanced(pool)

    # 3. Admin global erasure (space_id=None) excludes personal spaces in BOTH derived queries
    pool.executed.clear()
    pool.fetchall_queue.extend(
        [
            [{"id": "m_alice_shared"}],
            [],
            [{"id": "obs_shared_2"}],
            [],
        ]
    )
    await repo.cascade_erase_subject(admin, None, "alice")
    global_derived_sqls = [
        sql for sql, _ in pool.executed if "m.layer = 'L2_observation'" in sql
    ]
    assert len(global_derived_sqls) >= 2
    for gsql in global_derived_sqls:
        assert "LEFT(m.space_id, 9) != 'personal:'" in gsql
        assert "sp.kind = 'personal'" in gsql
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_get_provenance_source_acl_and_restricted_write_helper() -> None:
    """PG get_provenance pushes 4-tier source ACL; restricted write helper enforces SQL ACL."""
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(
        tenant_id="t_pg_m3", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    admin = RequestContext(
        tenant_id="t_pg_m3", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )

    # 1. get_provenance joins memory_items m and pushes 4-tier source ACL onto memory_sources s
    pool.fetchone_queue.append({"?column?": 1})
    pool.fetchall_queue.append([])
    res = await repo.get_provenance(alice, "mem_sec_1")
    assert res == []
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg_m3",))
    prov_sql, _ = pool.executed[2]
    assert "JOIN memory_items m" in prov_sql
    assert "s.visibility = 'private' AND s.subject_id = %s" in prov_sql
    assert "s.visibility = 'agent' AND s.agent_id = %s" in prov_sql
    assert "s.visibility = 'restricted'" in prov_sql
    assert "NULLIF(BTRIM(s.uri_hint), '')" in prov_sql
    _assert_sql_placeholders_balanced(pool)

    # 2. assert_restricted_observation_writable rejects unauthorized member and allows authorized
    pool.executed.clear()
    pool.fetchone_queue.extend([{"kind": "team", "owner_id": "boss", "has_write_acl": True}, None])
    with pytest.raises(PermissionError):
        await repo.assert_restricted_observation_writable(
            alice,
            "team:eng",
            "mem://team/eng/sec/observations/obs_0123456789ab.md",
            "uri:mem://team/eng/sec",
        )
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_pg_m3",))
    _assert_sql_placeholders_balanced(pool)

    pool.executed.clear()
    pool.fetchone_queue.extend(
        [{"kind": "team", "owner_id": "boss", "has_write_acl": True}, {"?column?": 1}]
    )
    await repo.assert_restricted_observation_writable(
        alice,
        "team:eng",
        "mem://team/eng/sec/observations/obs_0123456789ab.md",
        "uri:mem://team/eng/sec",
    )
    _assert_sql_placeholders_balanced(pool)

    # Admin short-circuits with 0 SQL queries
    pool.executed.clear()
    await repo.assert_restricted_observation_writable(
        admin,
        "team:eng",
        "mem://team/eng/sec/observations/obs_0123456789ab.md",
        "uri:mem://team/eng/sec",
    )
    assert pool.executed == []


async def test_postgres_v10_subject_keys_cold_archive_and_13_table_erasure() -> None:
    """Verify PG RLS tenant binding, SQL pushdown, concurrency locks, and 13-table erasure."""
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    now = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
    alice = RequestContext(
        tenant_id="t_v10", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    owner_u = RequestContext(
        tenant_id="t_v10", user_id="owner_u", agent_id="agent_o", roles=["owner"]
    )
    admin = RequestContext(
        tenant_id="t_v10", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )
    other_tenant = RequestContext(
        tenant_id="t_other", user_id="mallory", agent_id="agent_m", roles=["admin"]
    )
    alice_hash = compute_subject_key_hash("t_v10", "alice")

    # 1. create_subject_key uses advisory lock, auto-increments key_version, rejects cross-tenant
    k1 = SubjectKeyRecord(
        id="skey_pg_1",
        tenant_id="t_v10",
        subject_id_hash=alice_hash,
        key_version=1,
        kms_provider="local",
        kek_id="master-v1",
        wrapped_dek="d3JhcA==",
        dek_nonce="bm9uY2U=",
        created_at=now,
    )
    with pytest.raises(PermissionError):
        await repo.create_subject_key(other_tenant, k1)
    assert pool.executed == []

    pool.fetchone_queue.extend(
        [
            {"max_ver": 2},
            {
                "id": "skey_pg_1",
                "tenant_id": "t_v10",
                "subject_id_hash": alice_hash,
                "key_version": 3,
                "kms_provider": "local",
                "kek_id": "master-v1",
                "wrapped_dek": "d3JhcA==",
                "dek_nonce": "bm9uY2U=",
                "status": "active",
                "created_at": now,
                "destroyed_at": None,
            },
        ]
    )
    created = await repo.create_subject_key(alice, k1)
    assert created.key_version == 3
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_v10",))
    assert any("pg_advisory_xact_lock" in sql for sql, _ in pool.executed)
    insert_sql, insert_params = next(
        (sql, params) for sql, params in pool.executed if "INSERT INTO subject_keys" in sql
    )
    assert insert_params[3] == 3
    _assert_sql_placeholders_balanced(pool)

    # RLS InsufficientPrivilege on subject_keys maps to PermissionError
    def _raise_skey_rls(sql: str, _params: Any) -> None:
        if "INSERT INTO subject_keys" in sql:
            raise psycopg.errors.InsufficientPrivilege("rls violation")

    pool.executed.clear()
    pool.fetchone_queue.append({"max_ver": 0})
    pool.on_execute = _raise_skey_rls
    try:
        with pytest.raises(PermissionError):
            await repo.create_subject_key(alice, k1)
    finally:
        pool.on_execute = None

    # 2. get_active_subject_key, get_subject_key_by_id, destroy_subject_keys
    pool.executed.clear()
    pool.fetchone_queue.append(
        {
            "id": "skey_pg_1",
            "tenant_id": "t_v10",
            "subject_id_hash": alice_hash,
            "key_version": 3,
            "kms_provider": "local",
            "kek_id": "master-v1",
            "wrapped_dek": "d3JhcA==",
            "dek_nonce": "bm9uY2U=",
            "status": "active",
            "created_at": now,
            "destroyed_at": None,
        }
    )
    active = await repo.get_active_subject_key(alice, "alice")
    assert active is not None and active.id == "skey_pg_1"
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_v10",))
    assert alice_hash in pool.executed[1][1]
    _assert_sql_placeholders_balanced(pool)

    pool.executed.clear()
    pool.fetchone_queue.append(None)
    assert await repo.get_subject_key_by_id(alice, "skey_missing") is None
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_v10",))
    _assert_sql_placeholders_balanced(pool)

    # Unauthorized non-admin cannot destroy another subject's keys
    with pytest.raises(PermissionError):
        await repo.destroy_subject_keys(alice, "bob")

    pool.executed.clear()
    pool.next_rowcount = 1
    assert await repo.destroy_subject_keys(admin, "alice") == 1
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_v10",))
    upd_sql, upd_params = pool.executed[1]
    assert "UPDATE subject_keys" in upd_sql
    assert "wrapped_dek = ''" in upd_sql and "dek_nonce = ''" in upd_sql
    assert "status = 'destroyed'" in upd_sql
    assert alice_hash in upd_params
    _assert_sql_placeholders_balanced(pool)

    # 3. list_archivable_sources checks owner/admin & pushes JSONB offloaded predicate
    pool.executed.clear()
    pool.fetchone_queue.append({"kind": "team", "owner_id": "owner_u"})
    with pytest.raises(PermissionError):
        await repo.list_archivable_sources(alice, "team:eng")

    pool.executed.clear()
    pool.fetchone_queue.append({"kind": "team", "owner_id": "owner_u"})
    pool.fetchall_queue.append([])
    rows = await repo.list_archivable_sources(
        owner_u, "team:eng", older_than_days=14, include_offloaded=True, limit=25
    )
    assert rows == []
    list_sql, _ = pool.executed[2]
    assert "NOT EXISTS" in list_sql and "cold_archive_blobs" in list_sql
    assert "s.extract_status = 'done'" in list_sql
    assert "s.metadata_json -> 'offloaded'" in list_sql
    _assert_sql_placeholders_balanced(pool)

    # 4. mark_source_archived uses FOR UPDATE, returns False when concurrently erased,
    #    merges metadata without touching content_hash
    blob = ColdArchiveBlob(
        source_id="src_pg_1",
        tenant_id="t_v10",
        space_id="team:eng",
        subject_id="alice",
        object_key="memohub/t_v10/team%3Aeng/h/src_pg_1.mha1",
        archive_uri="s3://bucket/memohub/t_v10/team%3Aeng/h/src_pg_1.mha1",
        key_id="skey_pg_1",
        ciphertext_sha256="a" * 64,
        plaintext_sha256="b" * 64,
        plaintext_bytes=120,
        ciphertext_bytes=152,
        archived_at=now,
    )
    pool.executed.clear()
    pool.fetchone_queue.extend([{"kind": "team", "owner_id": "owner_u"}, None])
    assert (
        await repo.mark_source_archived(owner_u, blob, placeholder="[ARCHIVED:src_pg_1]") is False
    )
    assert "FOR UPDATE" in pool.executed[2][0]
    assert not any("INSERT INTO cold_archive_blobs" in sql for sql, _ in pool.executed)
    _assert_sql_placeholders_balanced(pool)

    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "owner_u"},
            {"id": "src_pg_1", "subject_id": "alice", "metadata_json": {"origin": "hook"}},
        ]
    )
    assert (
        await repo.mark_source_archived(owner_u, blob, placeholder="[ARCHIVED:src_pg_1]") is True
    )
    upd_src_sql, upd_src_params = next(
        (sql, params) for sql, params in pool.executed if "UPDATE memory_sources" in sql
    )
    assert "content_hash" not in upd_src_sql
    assert upd_src_params[0] == "[ARCHIVED:src_pg_1]"
    assert isinstance(upd_src_params[1], Jsonb)
    assert upd_src_params[1].obj["origin"] == "hook"
    assert upd_src_params[1].obj["archived"] is True
    assert upd_src_params[1].obj["archive_key_id"] == "skey_pg_1"
    _assert_sql_placeholders_balanced(pool)

    # 5. get_cold_archive_blobs & list_subject_archive_blobs
    pool.executed.clear()
    pool.fetchall_queue.append(
        [
            {
                "source_id": blob.source_id,
                "tenant_id": blob.tenant_id,
                "space_id": blob.space_id,
                "subject_id": blob.subject_id,
                "object_key": blob.object_key,
                "archive_uri": blob.archive_uri,
                "key_id": blob.key_id,
                "ciphertext_sha256": blob.ciphertext_sha256,
                "plaintext_sha256": blob.plaintext_sha256,
                "plaintext_bytes": blob.plaintext_bytes,
                "ciphertext_bytes": blob.ciphertext_bytes,
                "archived_at": blob.archived_at,
            }
        ]
    )
    got_map = await repo.get_cold_archive_blobs(owner_u, ["src_pg_1"])
    assert list(got_map.keys()) == ["src_pg_1"]
    _assert_sql_placeholders_balanced(pool)

    # Unauthorized caller gets [] without querying blobs
    pool.executed.clear()
    pool.fetchone_queue.append({"kind": "team", "owner_id": "owner_u"})
    assert await repo.list_subject_archive_blobs(alice, "team:eng", "bob") == []
    assert not any("FROM cold_archive_blobs" in sql for sql, _ in pool.executed)

    # Admin global list excludes personal spaces
    pool.executed.clear()
    pool.fetchall_queue.append([])
    assert await repo.list_subject_archive_blobs(admin, None, "alice") == []
    list_blob_sql, _ = pool.executed[1]
    assert "FROM cold_archive_blobs" in list_blob_sql
    assert "LEFT(cold_archive_blobs.space_id, 9) != 'personal:'" in list_blob_sql
    _assert_sql_placeholders_balanced(pool)

    # 6. cascade_erase_subject skips destroying subject_keys when remaining_blobs > 0
    pool.executed.clear()
    pool.fetchone_queue.extend([{"kind": "team", "owner_id": "owner_u"}, {"cnt": 1}])
    pool.next_rowcount = 1
    partial_counts = await repo.cascade_erase_subject(admin, "team:eng", "alice")
    assert partial_counts["archive_blobs"] == 1
    assert partial_counts["destroyed_keys"] == 0
    assert not any("UPDATE subject_keys" in sql for sql, _ in pool.executed)
    assert not any("DELETE FROM erasure_requests" in sql for sql, _ in pool.executed)
    assert not any("DELETE FROM tenant_quotas" in sql for sql, _ in pool.executed)
    assert not any("DELETE FROM usage_ledger" in sql for sql, _ in pool.executed)
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_v10_m2_preview_verify_keys_and_erasure_requests() -> None:
    """Verify PG RLS tenant binding, SQL pushdown, read-only preview/verify & erasure_requests."""
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    now = datetime(2026, 12, 4, 16, 0, tzinfo=UTC)
    alice = RequestContext(
        tenant_id="t_m2", user_id="alice", agent_id="agent_a", roles=["member"]
    )
    bob = RequestContext(tenant_id="t_m2", user_id="bob", agent_id="agent_b", roles=["member"])
    admin = RequestContext(
        tenant_id="t_m2", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )
    other_tenant = RequestContext(
        tenant_id="t_other", user_id="boss", agent_id="agent_admin", roles=["admin"]
    )
    alice_hash = compute_subject_key_hash("t_m2", "alice")

    # 1. Unauthorized preview_subject_erasure & verify_subject_erasure_residue raise PermissionError
    pool.fetchone_queue.append({"kind": "team", "owner_id": "owner_u"})
    with pytest.raises(PermissionError):
        await repo.preview_subject_erasure(bob, "team:eng", "alice")
    pool.fetchone_queue.append({"kind": "personal", "owner_id": "alice"})
    with pytest.raises(PermissionError):
        await repo.verify_subject_erasure_residue(admin, "personal:alice", "alice")

    # 2. preview_subject_erasure is strictly READ-ONLY, computes derived_observations & active_keys
    pool.executed.clear()
    pool.fetchall_queue.extend(
        [
            [{"id": "m_own_1"}],  # own_mem_rows
            [{"id": "obs_derived_1"}],  # source_derived_rows
            [],  # frontier expansion
        ]
    )
    pool.fetchone_queue.extend(
        [
            {"cnt": 3},  # provenance
            {"cnt": 4},  # revisions
            {"cnt": 2},  # memory_links
            {"cnt": 1},  # entities
            {"cnt": 1},  # archive_blobs (in scope)
            {"cnt": 2},  # sources
            {"cnt": 1},  # profiles
            {"cnt": 2},  # slots
            {"cnt": 1},  # reviews
            {"cnt": 2},  # memory_resources
            {"cnt": 3},  # resource_chunks
            {"cnt": 4},  # memory_tags
            {"cnt": 1},  # mental_models
            {"cnt": 2},  # entity_aliases
            {"cnt": 1},  # scoped_api_keys
            {"cnt": 2, "enc_cnt": 1},  # memory_attachments
            {"cnt": 3},  # sync_cursors
            {"cnt": 1},  # sync_connectors
            {"cnt": 2},  # total_subject_blobs + encrypted attachments -> remaining == 0!
            {"cnt": 1},  # active subject_keys
        ]
    )
    preview = await repo.preview_subject_erasure(admin, None, "alice")
    assert preview == {
        "items": 2,
        "derived_observations": 1,
        "sources": 2,
        "profiles": 1,
        "provenance": 3,
        "revisions": 4,
        "slots": 2,
        "reviews": 1,
        "memory_links": 2,
        "entities": 1,
        "archive_blobs": 1,
        "memory_resources": 2,
        "resource_chunks": 3,
        "memory_tags": 4,
        "mental_models": 1,
        "entity_aliases": 2,
        "scoped_api_keys": 1,
        "memory_attachments": 2,
        "sync_cursors": 3,
        "sync_connectors": 1,
        "active_keys": 1,
    }
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_m2",))
    for sql, _ in pool.executed[1:]:
        upper = sql.upper()
        assert "DELETE " not in upper and "UPDATE " not in upper and "INSERT " not in upper
    _assert_sql_placeholders_balanced(pool)

    # 2b. preview_subject_erasure returns active_keys=0 without querying subject_keys
    #     when out-of-scope archived blobs remain in another space
    pool.executed.clear()
    pool.fetchall_queue.extend([[], []])
    pool.fetchone_queue.extend(
        [
            {"cnt": 0},  # provenance
            {"cnt": 0},  # revisions
            {"cnt": 0},  # memory_links
            {"cnt": 0},  # entities
            {"cnt": 1},  # archive_blobs in scope
            {"cnt": 1},  # sources
            {"cnt": 0},  # profiles
            {"cnt": 0},  # slots
            {"cnt": 0},  # reviews
            {"cnt": 0},  # memory_resources
            {"cnt": 0},  # resource_chunks
            {"cnt": 0},  # memory_tags
            {"cnt": 0},  # mental_models
            {"cnt": 0},  # entity_aliases
            {"cnt": 0},  # scoped_api_keys
            {"cnt": 0, "enc_cnt": 0},  # memory_attachments
            {"cnt": 0},  # sync_cursors
            {"cnt": 0},  # sync_connectors
            {"cnt": 2},  # total_subject_blobs > 1 -> remaining == 1!
        ]
    )
    partial_preview = await repo.preview_subject_erasure(admin, None, "alice")
    assert partial_preview["archive_blobs"] == 1
    assert partial_preview["active_keys"] == 0
    assert not any("FROM subject_keys" in sql for sql, _ in pool.executed)
    _assert_sql_placeholders_balanced(pool)

    # 3. verify_subject_erasure_residue returns all 25 keys with SQLite vec/fts indexes = 0 on PG
    pool.executed.clear()
    pool.fetchall_queue.extend([[], []])  # own_mem_rows, source_derived_rows
    pool.fetchone_queue.extend(
        [
            {"cnt": 0},  # provenance
            {"cnt": 0},  # revisions
            {"cnt": 0},  # memory_links
            {"cnt": 0},  # entities
            {"cnt": 0},  # archive_blobs
            {"cnt": 0},  # sources
            {"cnt": 0},  # profiles
            {"cnt": 0},  # slots
            {"cnt": 0},  # reviews
            {"cnt": 0},  # memory_resources
            {"cnt": 0},  # resource_chunks
            {"cnt": 0},  # memory_tags
            {"cnt": 0},  # mental_models
            {"cnt": 0},  # entity_aliases
            {"cnt": 0},  # scoped_api_keys
            {"cnt": 0, "enc_cnt": 0},  # memory_attachments
            {"cnt": 0},  # sync_cursors
            {"cnt": 0},  # sync_connectors
            {"cnt": 0},  # total_subject_blobs
            {"cnt": 0},  # active_subject_keys
        ]
    )
    residue = await repo.verify_subject_erasure_residue(admin, None, "alice")
    assert len(residue) == 25
    assert residue["memory_vec"] == 0
    assert residue["memory_fts"] == 0
    assert residue["resource_chunks_vec"] == 0
    assert residue["resource_chunks_fts"] == 0
    assert sum(residue.values()) == 0
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_m2",))
    _assert_sql_placeholders_balanced(pool)

    # 4. list_active_subject_key_ids filters by tenant_id, subject_id_hash, status='active'
    pool.executed.clear()
    pool.fetchall_queue.append([{"id": "skey_1"}, {"id": "skey_2"}])
    key_ids = await repo.list_active_subject_key_ids(alice, "alice")
    assert key_ids == ["skey_1", "skey_2"]
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_m2",))
    assert "status = 'active'" in pool.executed[1][0]
    assert alice_hash in pool.executed[1][1]
    _assert_sql_placeholders_balanced(pool)

    # 5. save_erasure_request, get_erasure_request, list_erasure_requests
    scan = PostScanVerificationResult(
        db_residue=residue,
        total_residue=0,
        verified_zero=True,
        scanned_at=now,
    )
    rec = ErasureRequestRecord(
        id="erase_pg_1",
        tenant_id="t_m2",
        space_id="team:eng",
        subject_id_hash=alice_hash,
        requested_by="boss",
        reason="audit",
        status=ErasureStatus.COMPLETED,
        erased_counts={"items": 2},
        post_scan=scan,
        destroyed_key_ids=["skey_1"],
        certificate={"request_id": "erase_pg_1", "subject_id_hash": alice_hash},
        certificate_sha256="a" * 64,
        signature_algorithm="hmac-sha256",
        signing_key_id="erasure-hmac-v1",
        signature="b" * 64,
        created_at=now,
        completed_at=now,
    )
    with pytest.raises(PermissionError):
        await repo.save_erasure_request(other_tenant, rec)

    rec_row = {
        "id": rec.id,
        "tenant_id": rec.tenant_id,
        "space_id": rec.space_id,
        "subject_id_hash": rec.subject_id_hash,
        "requested_by": rec.requested_by,
        "reason": rec.reason,
        "status": rec.status.value,
        "erased_counts_json": rec.erased_counts,
        "post_scan_json": scan.model_dump(mode="json"),
        "destroyed_key_ids_json": rec.destroyed_key_ids,
        "certificate_json": rec.certificate,
        "certificate_sha256": rec.certificate_sha256,
        "signature_algorithm": rec.signature_algorithm,
        "signing_key_id": rec.signing_key_id,
        "signature": rec.signature,
        "created_at": now,
        "completed_at": now,
    }
    pool.executed.clear()
    pool.fetchone_queue.append(rec_row)
    stored = await repo.save_erasure_request(admin, rec)
    assert stored.id == "erase_pg_1"
    ins_sql, ins_params = pool.executed[1]
    assert "INSERT INTO erasure_requests" in ins_sql
    assert isinstance(ins_params[7], Jsonb)
    assert isinstance(ins_params[8], Jsonb)
    assert isinstance(ins_params[9], Jsonb)
    assert isinstance(ins_params[10], Jsonb)
    _assert_sql_placeholders_balanced(pool)

    # RLS InsufficientPrivilege -> PermissionError, UniqueViolation -> ConflictError
    for exc_cls, expected_cls in (
        (psycopg.errors.InsufficientPrivilege, PermissionError),
        (psycopg.errors.UniqueViolation, ConflictError),
    ):
        def _raise_err(sql: str, _params: Any, _cls: Any = exc_cls) -> None:
            if "INSERT INTO erasure_requests" in sql:
                raise _cls("pg error")

        pool.on_execute = _raise_err
        try:
            with pytest.raises(expected_cls):
                await repo.save_erasure_request(admin, rec)
        finally:
            pool.on_execute = None

    # get_erasure_request pushes tenant + caller visibility predicate into SQL
    pool.executed.clear()
    pool.fetchone_queue.append(rec_row)
    got = await repo.get_erasure_request(alice, "erase_pg_1")
    assert got is not None and got.id == "erase_pg_1"
    get_sql, get_params = pool.executed[1]
    assert "FROM erasure_requests" in get_sql
    assert "requested_by = %s" in get_sql and "subject_id_hash = %s" in get_sql
    assert get_params == ("t_m2", "erase_pg_1", 0, "alice", alice_hash)
    _assert_sql_placeholders_balanced(pool)

    # list_erasure_requests pushes space_id filter and DESC ordering into SQL
    pool.executed.clear()
    pool.fetchall_queue.append([rec_row])
    listed = await repo.list_erasure_requests(admin, space_id="team:eng", limit=10)
    assert [r.id for r in listed] == ["erase_pg_1"]
    list_sql, list_params = pool.executed[1]
    assert "space_id = %s" in list_sql
    assert "ORDER BY created_at DESC, id DESC" in list_sql
    assert "LIMIT %s" in list_sql
    assert list_params[-2:] == ["team:eng", 10]
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_v10_m3_quotas_usage_ledger_and_resource_usage() -> None:
    """Verify PG RLS tenant binding, SQL pushdown, OCTET_LENGTH & UTC day grouping for M3."""
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    now = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    month_start = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)

    # 1. get_tenant_quota & upsert_tenant_quota set app.tenant_id first
    pool.fetchone_queue.append(None)
    assert await repo.get_tenant_quota("t_m3") is None
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_m3",))
    assert "FROM tenant_quotas" in pool.executed[1][0]
    _assert_sql_placeholders_balanced(pool)

    quota = TenantQuotaRecord(
        tenant_id="t_m3",
        max_qps=15,
        monthly_token_budget=500_000,
        max_active_memories=200,
        max_storage_bytes=2_000_000,
        updated_by="admin_1",
        updated_at=now,
    )
    pool.executed.clear()
    pool.fetchone_queue.append(
        {
            "tenant_id": "t_m3",
            "max_qps": 15,
            "monthly_token_budget": 500_000,
            "max_active_memories": 200,
            "max_storage_bytes": 2_000_000,
            "updated_by": "admin_1",
            "updated_at": now,
        }
    )
    stored_q = await repo.upsert_tenant_quota(quota)
    assert stored_q.max_qps == 15
    assert stored_q.monthly_token_budget == 500_000
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_m3",))
    assert "INSERT INTO tenant_quotas" in pool.executed[1][0]
    assert "ON CONFLICT (tenant_id) DO UPDATE" in pool.executed[1][0]
    _assert_sql_placeholders_balanced(pool)

    # 2. record_usage_entry + RLS InsufficientPrivilege / UniqueViolation mapping
    entry = UsageLedgerEntry(
        id="usage_pg_1",
        tenant_id="t_m3",
        space_id="team:eng",
        operation=UsageOperation.EXTRACT,
        model="deepseek-chat",
        prompt_tokens=120,
        completion_tokens=60,
        total_tokens=180,
        cost_usd=0.00025,
        estimated=True,
        latency_ms=42.5,
        created_at=now,
    )
    pool.executed.clear()
    pool.fetchone_queue.append(
        {
            "id": entry.id,
            "tenant_id": entry.tenant_id,
            "space_id": entry.space_id,
            "operation": entry.operation.value,
            "model": entry.model,
            "prompt_tokens": entry.prompt_tokens,
            "completion_tokens": entry.completion_tokens,
            "total_tokens": entry.total_tokens,
            "cost_usd": entry.cost_usd,
            "estimated": entry.estimated,
            "latency_ms": entry.latency_ms,
            "created_at": now,
        }
    )
    stored_e = await repo.record_usage_entry(entry)
    assert stored_e.id == "usage_pg_1"
    assert stored_e.estimated is True
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_m3",))
    assert "INSERT INTO usage_ledger" in pool.executed[1][0]
    _assert_sql_placeholders_balanced(pool)

    for exc_cls, expected_cls in (
        (psycopg.errors.InsufficientPrivilege, PermissionError),
        (psycopg.errors.UniqueViolation, ConflictError),
    ):

        def _raise_usage_err(sql: str, _params: Any, _cls: Any = exc_cls) -> None:
            if "INSERT INTO usage_ledger" in sql:
                raise _cls("pg error")

        pool.on_execute = _raise_usage_err
        try:
            with pytest.raises(expected_cls):
                await repo.record_usage_entry(entry)
        finally:
            pool.on_execute = None

    # 3. query_usage_summary sets RLS, filters inclusively, groups UTC day via AT TIME ZONE 'UTC'
    pool.executed.clear()
    pool.fetchone_queue.append(
        {
            "total_calls": 2,
            "prompt_tokens": 300,
            "completion_tokens": 100,
            "total_tokens": 400,
            "total_cost_usd": 0.00030000000000000003,
            "estimated_calls": 1,
        }
    )
    pool.fetchall_queue.extend(
        [
            [
                {
                    "bucket_key": "extract",
                    "call_count": 2,
                    "prompt_tokens": 300,
                    "completion_tokens": 100,
                    "total_tokens": 400,
                    "cost_usd": 0.00030000000000000003,
                    "estimated_calls": 1,
                }
            ],
            [
                {
                    "bucket_key": "deepseek-chat",
                    "call_count": 2,
                    "prompt_tokens": 300,
                    "completion_tokens": 100,
                    "total_tokens": 400,
                    "cost_usd": 0.0003,
                    "estimated_calls": 1,
                }
            ],
            [
                {
                    "bucket_key": "team:eng",
                    "call_count": 2,
                    "prompt_tokens": 300,
                    "completion_tokens": 100,
                    "total_tokens": 400,
                    "cost_usd": 0.0003,
                    "estimated_calls": 1,
                }
            ],
            [
                {
                    "bucket_key": "2026-12-05",
                    "call_count": 2,
                    "prompt_tokens": 300,
                    "completion_tokens": 100,
                    "total_tokens": 400,
                    "cost_usd": 0.0003,
                    "estimated_calls": 1,
                }
            ],
        ]
    )
    summary = await repo.query_usage_summary(
        "t_m3",
        from_ts=month_start,
        to_ts=now,
        space_id="team:eng",
        operation=UsageOperation.EXTRACT,
    )
    assert summary.total_calls == 2
    assert summary.total_cost_usd == 0.0003
    assert summary.by_operation[0].cost_usd == 0.0003
    assert summary.by_day[0].key == "2026-12-05"
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_m3",))
    totals_sql = pool.executed[1][0]
    assert "created_at >= %s" in totals_sql
    assert "created_at <= %s" in totals_sql
    assert "space_id = %s" in totals_sql
    assert "operation = %s" in totals_sql
    day_sql = pool.executed[5][0]
    assert "AT TIME ZONE 'UTC'" in day_sql
    assert "ORDER BY bucket_key ASC" in day_sql
    _assert_sql_placeholders_balanced(pool)

    # 4. get_tenant_resource_usage sums items, sources, resources, archive & attachment bytes
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {"active_memories": 7, "items_bytes": 1200},
            {"sources_bytes": 3400},
            {"resources_bytes": 2560},
            {"archive_bytes": 8192},
            {"attachments_bytes": 4096},
            {"current_month_tokens": 9500, "current_month_cost_usd": 0.0123456789},
        ]
    )
    res = await repo.get_tenant_resource_usage("t_m3", month_start=month_start)
    assert res.active_memories == 7
    assert res.storage_bytes == 1200 + 3400 + 2560 + 8192 + 4096
    assert res.current_month_tokens == 9500
    assert res.current_month_cost_usd == 0.01234568
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_m3",))
    assert "OCTET_LENGTH(text)" in pool.executed[1][0]
    assert "status != 'deleted'" in pool.executed[1][0]
    assert "OCTET_LENGTH(content)" in pool.executed[2][0]
    assert "deleted_at IS NULL" in pool.executed[2][0]
    assert "FROM memory_resources" in pool.executed[3][0]
    assert "OCTET_LENGTH(content)" in pool.executed[3][0]
    assert "plaintext_bytes" in pool.executed[4][0]
    assert "FROM memory_attachments" in pool.executed[5][0]
    assert "byte_size" in pool.executed[5][0]
    assert "FROM usage_ledger" in pool.executed[6][0]
    assert "created_at >= %s" in pool.executed[6][0]
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_v11_m1_resources_tags_grep_and_prefix_ref_mock() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(
        tenant_id="t_v11", user_id="alice", agent_id="claude", roles=["member"]
    )
    now = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)

    res = MemoryResource(
        id="res_pg_1",
        tenant_id="t_v11",
        space_id="team:eng",
        subject_id="alice",
        agent_id="claude",
        visibility=Visibility.TEAM,
        uri_path="mem://resources/team/guide.md",
        title="Guide",
        summary_l0="Guide L0",
        outline_l1="# Guide",
        content="# Guide\nPostgres HNSW",
        content_hash="h_pg_res",
        char_count=21,
        line_count=2,
        chunk_count=1,
        created_at=now,
        updated_at=now,
    )
    chk = ResourceChunk(
        id="chk_pg_1",
        tenant_id="t_v11",
        space_id="team:eng",
        resource_id=res.id,
        subject_id="alice",
        agent_id="claude",
        visibility=Visibility.TEAM,
        uri_path=res.uri_path,
        chunk_index=0,
        heading_breadcrumb="# Guide",
        start_line=1,
        end_line=2,
        text=res.content,
        content_hash="h_pg_chk",
        created_at=now,
    )

    # 1. save_resource_with_chunks enforces RLS, write access, inserts resource + chunks + tags
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "alice", "has_write_acl": True},  # space write row
            None,  # active content_hash dedup check
            {
                "id": res.id,
                "tenant_id": res.tenant_id,
                "space_id": res.space_id,
                "subject_id": res.subject_id,
                "agent_id": res.agent_id,
                "visibility": res.visibility.value,
                "uri_path": res.uri_path,
                "title": res.title,
                "summary_l0": res.summary_l0,
                "outline_l1": res.outline_l1,
                "content": res.content,
                "content_hash": res.content_hash,
                "char_count": res.char_count,
                "line_count": res.line_count,
                "chunk_count": res.chunk_count,
                "pii_redacted": False,
                "matched_guard_rules_json": [],
                "metadata_json": {},
                "media_type": "text/markdown",
                "attachment_uri": None,
                "source_connector": None,
                "external_etag": None,
                "external_ref": None,
                "status": "active",
                "created_at": now,
                "updated_at": now,
                "deleted_at": None,
            },
        ]
    )
    saved_res, created = await repo.save_resource_with_chunks(
        alice, res, [chk], [[1.0, 0.0, 0.0, 0.0]], tags=["postgres"]
    )
    assert created is True
    assert saved_res.id == res.id
    assert saved_res.tags == ["postgres"]
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_v11",))
    assert any("INSERT INTO memory_resources" in sql for sql, _ in pool.executed)
    assert any("INSERT INTO resource_chunks" in sql for sql, _ in pool.executed)
    assert any("INSERT INTO memory_tags" in sql for sql, _ in pool.executed)
    _assert_sql_placeholders_balanced(pool)

    # 2. hybrid_search_resources uses Vector <=>, to_tsquery('simple', ...), ACL & tag pushdown
    pool.executed.clear()
    pool.fetchall_queue.extend([[], []])
    hits = await repo.hybrid_search_resources(
        alice,
        "team:eng",
        "Postgres HNSW",
        [1.0, 0.0, 0.0, 0.0],
        top_k=5,
        filters=RecallFilters(tags=["postgres"]),
    )
    assert hits == []
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_v11",))
    assert any("FROM resource_chunks c" in sql and "<=>" in sql for sql, _ in pool.executed)
    assert any("FROM memory_tags" in sql for sql, _ in pool.executed)
    _assert_sql_placeholders_balanced(pool)

    # 3. list_space_tags enforces ACL and returns paginated counts
    pool.executed.clear()
    pool.fetchone_queue.append({"total": 1})
    pool.fetchall_queue.append(
        [{"tag": "postgres", "cnt": 2, "memory_cnt": 1, "resource_cnt": 1}]
    )
    tags, total = await repo.list_space_tags(alice, "team:eng", prefix="post", limit=10, offset=0)
    assert total == 1
    assert len(tags) == 1 and tags[0].tag == "postgres" and tags[0].count == 2
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_v11",))
    _assert_sql_placeholders_balanced(pool)

    # 4. scan_grep_candidates enforces 4-tier SQL ACL across memories/resources/slots
    pool.executed.clear()
    pool.fetchall_queue.extend([[], [], [], []])
    cands = await repo.scan_grep_candidates(alice, "team:eng", uri_prefix="mem://")
    assert cands == []
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_v11",))
    assert any("FROM memory_items m" in sql for sql, _ in pool.executed)
    assert any("FROM resource_chunks c" in sql for sql, _ in pool.executed)
    assert any("FROM memory_slots s" in sql for sql, _ in pool.executed)
    _assert_sql_placeholders_balanced(pool)

    # 5. get_latest_source_for_external_ref queries base external_ref & metadata prefix_external_ref
    pool.executed.clear()
    pool.fetchone_queue.append(None)
    assert (
        await repo.get_latest_source_for_external_ref(alice, "team:eng", "alice", "sess-1") is None
    )
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_v11",))
    assert "prefix_external_ref" in pool.executed[1][0]
    _assert_sql_placeholders_balanced(pool)


async def test_postgres_v11_m2_mental_models_aliases_and_retraction_mock() -> None:
    pool = _FakePool()
    repo = PostgresRepository(
        "postgresql://memohub:memohub@127.0.0.1:5432/memohub",
        embedding_dim=4,
        pool=pool,
    )
    alice = RequestContext(
        tenant_id="t_v11m2", user_id="alice", agent_id="claude", roles=["member"]
    )
    now = datetime(2026, 12, 6, 2, 0, tzinfo=UTC)

    # 1. upsert_mental_model enforces RLS and writes to mental_models
    mm = MentalModelRecord(
        id="mm_pg_1",
        tenant_id="t_v11m2",
        space_id="team:eng",
        slug="pg-arch",
        title="PG Arch",
        topic_query="postgres",
        visibility=Visibility.TEAM,
        owner_scope="team",
        user_id="alice",
        agent_id="claude",
        uri_path="mem://team/eng/mental-models/pg-arch.md",
        summary_md="# PG Arch",
        source_memory_ids=["m1"],
        evidence_count=1,
        created_at=now,
        updated_at=now,
        refreshed_at=now,
    )
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "alice", "has_write_acl": True},
            {
                "id": mm.id,
                "tenant_id": mm.tenant_id,
                "space_id": mm.space_id,
                "slug": mm.slug,
                "title": mm.title,
                "topic_query": mm.topic_query,
                "visibility": "team",
                "owner_scope": "team",
                "user_id": "alice",
                "agent_id": "claude",
                "uri_path": mm.uri_path,
                "summary_md": mm.summary_md,
                "source_memory_ids_json": ["m1"],
                "evidence_count": 1,
                "version": 1,
                "refreshed_at": now,
                "created_at": now,
                "updated_at": now,
            },
        ]
    )
    saved = await repo.upsert_mental_model(alice, mm)
    assert saved.slug == "pg-arch"
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_v11m2",))
    assert any("INSERT INTO mental_models" in sql for sql, _ in pool.executed)
    _assert_sql_placeholders_balanced(pool)

    # 2. upsert_entity_alias & resolve_entity_alias enforce RLS and visibility bucket
    pool.executed.clear()
    pool.fetchone_queue.extend(
        [
            {"kind": "team", "owner_id": "alice", "has_write_acl": True},
            {
                "id": "ealias_pg_1",
                "tenant_id": "t_v11m2",
                "space_id": "team:eng",
                "visibility": "team",
                "owner_scope": "team",
                "user_id": "alice",
                "agent_id": "claude",
                "uri_path": "mem://team/eng/infra.md",
                "entity_id": "ent_1",
                "alias_name": "PG16",
                "canonical_alias": "pg16",
                "created_at": now,
            },
        ]
    )
    saved_alias = await repo.upsert_entity_alias(
        alice,
        EntityAliasRecord(
            id="ealias_pg_1",
            tenant_id="t_v11m2",
            space_id="team:eng",
            visibility=Visibility.TEAM,
            owner_scope="team",
            user_id="alice",
            agent_id="claude",
            uri_path="mem://team/eng/infra.md",
            entity_id="ent_1",
            alias_name="PG16",
            canonical_alias="pg16",
            created_at=now,
        ),
    )
    assert saved_alias.canonical_alias == "pg16"
    assert any("INSERT INTO entity_aliases" in sql for sql, _ in pool.executed)
    _assert_sql_placeholders_balanced(pool)

    # 3. find_observations_by_parent_memory queries L2_observation with RLS
    pool.executed.clear()
    pool.fetchall_queue.append([])
    assert await repo.find_observations_by_parent_memory(alice, "team:eng", "m_parent") == []
    assert pool.executed[0] == ("SELECT set_config('app.tenant_id', %s, true)", ("t_v11m2",))
    assert any("L2_observation" in sql for sql, _ in pool.executed)
    _assert_sql_placeholders_balanced(pool)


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

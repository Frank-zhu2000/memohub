"""v0.3-M1 Stage 1 TDD tests: light-graph models, dual 004 DDL, repo contract & RerankClient."""

from __future__ import annotations

import inspect
import json
import re
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from memohub.config import Settings
from memohub.exceptions import ConfigurationError
from memohub.models import FactType, MemoryItem, MemoryLayer, MemoryStatus, Visibility

REPO_ROOT = Path(__file__).resolve().parent.parent
SQLITE_MIGRATIONS_DIR = REPO_ROOT / "src" / "memohub" / "storage" / "migrations" / "sqlite"
PG_MIGRATIONS_DIR = REPO_ROOT / "src" / "memohub" / "storage" / "migrations" / "postgres"
SQLITE_004_PATH = SQLITE_MIGRATIONS_DIR / "004_v03_light_graph.sql"
PG_004_PATH = PG_MIGRATIONS_DIR / "004_v03_light_graph.sql"
ENV_EXAMPLE_PATH = REPO_ROOT / ".env.example"

_WINDOWS_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[/\\]")
_LONG_SK_SECRET_RE = re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")


def _clear_rerank_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    for var in (
        "MEMOHUB_ENABLE_RERANK",
        "MEMOHUB_RERANK_BASE_URL",
        "MEMOHUB_RERANK_API_KEY",
        "MEMOHUB_RERANK_MODEL",
        "MEMOHUB_RERANK_TIMEOUT_S",
    ):
        monkeypatch.delenv(var, raising=False)


def _make_rerank_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "llm_api_key": "sk-primary-llm-secret-000",
        "embedding_api_key": "sk-primary-emb-secret-000",
        "enable_rerank": True,
        "rerank_base_url": "https://rerank.example/v1/",
        "rerank_api_key": "sk-rerank-secret-probe-999",
        "rerank_model": "BAAI/bge-reranker-v2-m3",
        "rerank_timeout_s": 12.5,
    }
    defaults.update(overrides)
    return Settings.model_validate(defaults)


def test_v03_light_graph_models_and_validations() -> None:
    """Verify LinkType, EntityRecord, MemoryLink, GraphQueryResponse & extended models."""
    from memohub.models import (
        EntityRecord,
        ExtractedFact,
        GraphNodeSummary,
        GraphQueryResponse,
        LinkType,
        MemoryLink,
        RecallRequest,
        RecallResponse,
    )

    assert LinkType.ENTITY_COOCCURRENCE == "entity_cooccurrence"
    assert LinkType.CAUSAL == "causal"
    assert LinkType.SUPERSEDES == "supersedes"
    assert LinkType.RELATED == "related"
    assert isinstance(LinkType.CAUSAL, str)

    entity = EntityRecord(
        tenant_id="t1",
        space_id="team:eng",
        name="ProjectAuroraSecret",
        canonical_name="projectaurorasecret",
    )
    uuid.UUID(entity.id)
    assert entity.visibility == Visibility.PRIVATE
    assert entity.owner_scope == ""
    assert entity.user_id == ""
    assert entity.agent_id == "default"
    assert entity.uri_path == "mem://"
    assert entity.entity_type == "concept"
    assert entity.mention_count == 1
    assert entity.created_at.tzinfo is not None
    assert entity.updated_at.tzinfo is not None

    link = MemoryLink(
        tenant_id="t1",
        space_id="team:eng",
        from_memory_id="mem_1",
        to_memory_id="mem_2",
        link_type=LinkType.CAUSAL,
    )
    uuid.UUID(link.id)
    assert link.entity_id == ""
    assert link.weight == 1.0
    assert link.created_at.tzinfo is not None

    with pytest.raises(ValidationError):
        MemoryLink(
            tenant_id="t1",
            space_id="team:eng",
            from_memory_id="mem_1",
            to_memory_id="mem_2",
            link_type=LinkType.RELATED,
            weight=0.0,
        )
    with pytest.raises(ValidationError):
        MemoryLink(
            tenant_id="t1",
            space_id="team:eng",
            from_memory_id="mem_1",
            to_memory_id="mem_2",
            link_type=LinkType.RELATED,
            weight=-0.5,
        )

    now = datetime.now(UTC)
    item = MemoryItem(
        id="mem_1",
        tenant_id="t1",
        space_id="team:eng",
        user_id="alice",
        visibility=Visibility.TEAM,
        uri_path="mem://team/eng/facts/mem_1.md",
        layer=MemoryLayer.L1_FACT,
        fact_type=FactType.PROCEDURE,
        text="Use uv for Python dependencies",
        valid_from=now,
        status=MemoryStatus.ACTIVE,
        version=2,
    )
    node = GraphNodeSummary.from_memory_item(item)
    assert node.id == "mem_1"
    assert node.space_id == "team:eng"
    assert node.user_id == "alice"
    assert node.visibility == Visibility.TEAM
    assert node.uri_path == "mem://team/eng/facts/mem_1.md"
    assert node.layer == MemoryLayer.L1_FACT
    assert node.category == "procedure"
    assert node.content == "Use uv for Python dependencies"
    assert node.status == MemoryStatus.ACTIVE
    assert node.valid_from == now
    assert node.valid_to is None
    assert node.version == 2

    resp = GraphQueryResponse(
        space_id="team:eng",
        hops=2,
        entities=[entity],
        links=[link],
        nodes=[node],
    )
    assert resp.space_id == "team:eng"
    assert resp.hops == 2
    assert len(resp.entities) == 1
    assert len(resp.links) == 1
    assert len(resp.nodes) == 1

    default_graph_resp = GraphQueryResponse(space_id="team:eng", hops=1)
    assert default_graph_resp.entities == []
    assert default_graph_resp.links == []
    assert default_graph_resp.nodes == []

    fact = ExtractedFact(text="MemoHub runs on FastAPI")
    assert fact.entities == []
    assert fact.causal_parent_indices == []
    rich_fact = ExtractedFact(
        text="Switched to pgvector because HNSW latency dropped",
        entities=["pgvector", "HNSW"],
        causal_parent_indices=[1, 2],
    )
    assert rich_fact.entities == ["pgvector", "HNSW"]
    assert rich_fact.causal_parent_indices == [1, 2]

    req_default = RecallRequest(query="architecture")
    assert req_default.graph_hops == 0
    assert req_default.enable_rerank is None
    assert RecallRequest(query="q", graph_hops=1, enable_rerank=True).graph_hops == 1
    assert RecallRequest(query="q", graph_hops=2, enable_rerank=False).graph_hops == 2

    with pytest.raises(ValidationError):
        RecallRequest(query="q", graph_hops=-1)
    with pytest.raises(ValidationError):
        RecallRequest(query="q", graph_hops=3)

    recall_resp = RecallResponse()
    assert recall_resp.graph_expanded_count == 0
    assert recall_resp.reranked is False


def test_settings_rerank_fields_and_env_example(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify MEMOHUB_* rerank settings defaults, env bindings, timeout > 0, and .env.example."""
    _clear_rerank_env(monkeypatch, tmp_path)

    cfg = Settings()
    assert cfg.enable_rerank is False
    assert cfg.rerank_base_url == ""
    assert cfg.rerank_api_key == ""
    assert cfg.rerank_model == ""
    assert cfg.rerank_timeout_s == 15.0

    monkeypatch.setenv("MEMOHUB_ENABLE_RERANK", "true")
    monkeypatch.setenv("MEMOHUB_RERANK_BASE_URL", "https://api.siliconflow.cn/v1")
    monkeypatch.setenv("MEMOHUB_RERANK_API_KEY", "sk-rerank-env-123")
    monkeypatch.setenv("MEMOHUB_RERANK_MODEL", "BAAI/bge-reranker-v2-m3")
    monkeypatch.setenv("MEMOHUB_RERANK_TIMEOUT_S", "22.5")

    configured = Settings()
    assert configured.enable_rerank is True
    assert configured.rerank_base_url == "https://api.siliconflow.cn/v1"
    assert configured.rerank_api_key == "sk-rerank-env-123"
    assert configured.rerank_model == "BAAI/bge-reranker-v2-m3"
    assert configured.rerank_timeout_s == 22.5

    monkeypatch.setenv("MEMOHUB_RERANK_TIMEOUT_S", "0")
    with pytest.raises(ValidationError):
        Settings()

    env_text = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
    for key in (
        "MEMOHUB_ENABLE_RERANK=",
        "MEMOHUB_RERANK_BASE_URL=",
        "MEMOHUB_RERANK_API_KEY=",
        "MEMOHUB_RERANK_MODEL=",
        "MEMOHUB_RERANK_TIMEOUT_S=",
    ):
        assert key in env_text, f"Missing {key} in .env.example"
    assert not _WINDOWS_DRIVE_PATH_RE.search(env_text)
    assert not _LONG_SK_SECRET_RE.search(env_text)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  ProjectAuroraSecret  ", "projectaurorasecret"),
        ('"MemoHub   Engine."', "memohub engine"),
        ("  'PostgreSQL\t16'  ", "postgresql 16"),
        ("《云原生架构》", "云原生架构"),
        ("【记忆中台】，", "记忆中台"),
        ("云", "云"),
        ("Go", "go"),
        ("C++", "c++"),
        ("C#", "c#"),
        ("Node.js", "node.js"),
        ("a", ""),
        ("1", ""),
        ("   ", ""),
        ("...!!!---", ""),
        ("", ""),
        ("A" * 150, "a" * 120),
    ],
)
def test_normalize_entity_name(raw: str, expected: str) -> None:
    """Verify entity normalization handles casefolding, punctuation, CJK/ASCII minimums & cap."""
    from memohub.storage.base import normalize_entity_name

    assert normalize_entity_name(raw) == expected


@pytest.mark.parametrize(
    ("uri_path", "expected_bucket"),
    [
        ("mem://team/eng/finance/mem_001.md", "mem://team/eng/finance"),
        ("mem://team/eng/finance/", "mem://team/eng/finance"),
        ("mem://team/eng/finance", "mem://team/eng/finance"),
        ("mem://team/v0.3", "mem://team/v0.3"),
        ("mem://team/eng/finance/report.json", "mem://team/eng/finance"),
        ("mem://team\\eng\\finance\\note.md", "mem://team/eng/finance"),
        ("mem://team/eng/sub/../finance/secret.md", "mem://team/eng/finance"),
        ("team/eng/finance/item.md", "mem://team/eng/finance"),
        ("mem://only_leaf.md", "mem://"),
        ("mem://", "mem://"),
        ("", "mem://"),
        ("   ", "mem://"),
        ("https://evil.example/a/b", "mem://"),
    ],
)
def test_normalize_restricted_uri_bucket(uri_path: str, expected_bucket: str) -> None:
    """Verify restricted URI bucketing extracts directory prefixes and falls back to mem://."""
    from memohub.storage.base import normalize_restricted_uri_bucket

    assert normalize_restricted_uri_bucket(uri_path) == expected_bucket


def test_compute_entity_owner_scope_across_all_four_visibilities() -> None:
    """Verify visibility-bucket owner_scope rules across PRIVATE/AGENT/RESTRICTED/TEAM."""
    from memohub.storage.base import compute_entity_owner_scope

    assert (
        compute_entity_owner_scope(
            Visibility.PRIVATE,
            user_id="alice",
            agent_id="codex",
            uri_path="mem://team/eng/finance/a.md",
        )
        == "user:alice"
    )
    assert (
        compute_entity_owner_scope(
            Visibility.AGENT,
            user_id="alice",
            agent_id="codex",
            uri_path="mem://team/eng/finance/a.md",
        )
        == "agent:codex"
    )
    assert (
        compute_entity_owner_scope(
            Visibility.RESTRICTED,
            user_id="alice",
            agent_id="codex",
            uri_path="mem://team/eng/finance/q4.md",
        )
        == "uri:mem://team/eng/finance"
    )
    assert (
        compute_entity_owner_scope(
            Visibility.TEAM,
            user_id="alice",
            agent_id="codex",
            uri_path="mem://team/eng/finance/q4.md",
        )
        == "team"
    )


def test_storage_repository_declares_five_light_graph_abstract_methods() -> None:
    """Verify StorageRepository declares all 5 async light-graph abstract methods accurately."""
    from memohub.storage.base import StorageRepository

    expected_methods = {
        "upsert_entity": ("self", "ctx", "entity"),
        "upsert_memory_link": ("self", "ctx", "link"),
        "find_recent_memories_for_entity": (
            "self",
            "ctx",
            "space_id",
            "entity_id",
            "exclude_memory_id",
            "limit",
        ),
        "expand_graph_neighbors": (
            "self",
            "ctx",
            "space_id",
            "seed_memory_ids",
            "hops",
            "as_of",
            "uri_prefix",
            "filters",
            "limit",
        ),
        "query_graph": (
            "self",
            "ctx",
            "space_id",
            "entity_name",
            "memory_id",
            "hops",
            "as_of",
            "limit",
        ),
    }

    for name, expected_params in expected_methods.items():
        method = getattr(StorageRepository, name, None)
        assert method is not None, f"Missing StorageRepository.{name}"
        assert getattr(method, "__isabstractmethod__", False) is True
        assert inspect.iscoroutinefunction(method), f"{name} must be async def"
        sig = inspect.signature(method)
        assert tuple(sig.parameters.keys()) == expected_params


def test_dual_004_light_graph_migrations_symmetry_rls_and_sqlite_execution() -> None:
    """Verify SQLite & PG 004 DDL symmetry, non-null entity_id UNIQUE key, and PG FORCE RLS."""
    assert SQLITE_004_PATH.is_file(), f"Missing {SQLITE_004_PATH}"
    assert PG_004_PATH.is_file(), f"Missing {PG_004_PATH}"

    sqlite_files = [p.name for p in sorted(SQLITE_MIGRATIONS_DIR.glob("*.sql"))]
    pg_files = [p.name for p in sorted(PG_MIGRATIONS_DIR.glob("*.sql"))]
    assert "004_v03_light_graph.sql" in sqlite_files
    assert sqlite_files[-1] == "009_v11_evolution_and_mental_models.sql"
    assert pg_files == sqlite_files

    sqlite_ddl = SQLITE_004_PATH.read_text(encoding="utf-8")
    pg_ddl = PG_004_PATH.read_text(encoding="utf-8")

    for label, ddl in (("sqlite", sqlite_ddl), ("postgres", pg_ddl)):
        assert "CREATE TABLE IF NOT EXISTS entities" in ddl, label
        assert "CREATE TABLE IF NOT EXISTS memory_links" in ddl, label
        assert "entity_id TEXT NOT NULL DEFAULT ''" in ddl, label
        assert (
            "UNIQUE (tenant_id, space_id, visibility, owner_scope, canonical_name)" in ddl
        ), label
        assert (
            "UNIQUE (tenant_id, space_id, from_memory_id, to_memory_id, link_type, entity_id)"
            in ddl
        ), label
        for idx_name in (
            "idx_entities_lookup",
            "idx_entities_owner",
            "idx_links_from",
            "idx_links_to",
            "idx_links_entity",
        ):
            assert f"CREATE INDEX IF NOT EXISTS {idx_name}" in ddl, (label, idx_name)

    # PostgreSQL FORCE RLS & exact policy names
    for table in ("entities", "memory_links"):
        assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;" in pg_ddl
        assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;" in pg_ddl
        assert f"DROP POLICY IF EXISTS {table}_tenant_isolation ON {table};" in pg_ddl
        assert f"CREATE POLICY {table}_tenant_isolation ON {table}" in pg_ddl
    assert pg_ddl.count("USING (tenant_id = current_setting('app.tenant_id', true))") == 2
    assert pg_ddl.count("WITH CHECK (tenant_id = current_setting('app.tenant_id', true))") == 2

    # Verify render_postgres_migration_sql auto-discovers 004_v03_light_graph.sql
    from memohub.storage.postgres_repo import render_postgres_migration_sql

    rendered_pg = render_postgres_migration_sql(1024)
    assert "CREATE TABLE IF NOT EXISTS entities" in rendered_pg
    assert "CREATE TABLE IF NOT EXISTS memory_links" in rendered_pg
    assert "CREATE POLICY entities_tenant_isolation ON entities" in rendered_pg
    assert "CREATE POLICY memory_links_tenant_isolation ON memory_links" in rendered_pg

    # Execute all SQLite migrations (twice for idempotency) and verify UNIQUE constraint behavior
    conn = sqlite3.connect(":memory:")
    try:
        for _ in range(2):
            for path in sorted(SQLITE_MIGRATIONS_DIR.glob("*.sql")):
                conn.executescript(path.read_text(encoding="utf-8"))

        # Insert causal link with default entity_id='' and verify duplicate fails UNIQUE check
        conn.execute(
            """
            INSERT INTO memory_links (
                id, tenant_id, space_id, from_memory_id, to_memory_id, link_type, created_at
            ) VALUES ('l1', 't1', 'team:eng', 'm1', 'm2', 'causal', '2026-01-01T00:00:00Z')
            """
        )
        row = conn.execute("SELECT entity_id, weight FROM memory_links WHERE id = 'l1'").fetchone()
        assert row == ("", 1.0)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO memory_links (
                    id, tenant_id, space_id, from_memory_id, to_memory_id, link_type, created_at
                ) VALUES ('l2', 't1', 'team:eng', 'm1', 'm2', 'causal', '2026-01-01T00:00:00Z')
                """
            )
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("overrides", "expected_fragment"),
    [
        ({"rerank_api_key": ""}, "MEMOHUB_RERANK_API_KEY"),
        ({"rerank_api_key": "   "}, "MEMOHUB_RERANK_API_KEY"),
        ({"rerank_model": ""}, "MEMOHUB_RERANK_MODEL"),
        ({"rerank_model": "   "}, "MEMOHUB_RERANK_MODEL"),
        ({"rerank_base_url": ""}, "MEMOHUB_RERANK_BASE_URL"),
        ({"rerank_base_url": "   "}, "MEMOHUB_RERANK_BASE_URL"),
        ({"rerank_base_url": "ftp://rerank.example/v1"}, "MEMOHUB_RERANK_BASE_URL"),
        ({"rerank_base_url": "https:///v1"}, "MEMOHUB_RERANK_BASE_URL"),
        ({"rerank_base_url": "https://rerank.example:badport/v1"}, "MEMOHUB_RERANK_BASE_URL"),
        (
            {"rerank_base_url": "https://user:topsecretpass@rerank.example/v1"},
            "MEMOHUB_RERANK_BASE_URL",
        ),
        (
            {"rerank_base_url": "https://rerank.example/v1?token=leak"},
            "MEMOHUB_RERANK_BASE_URL",
        ),
    ],
)
async def test_rerank_client_fails_fast_on_invalid_config(
    overrides: dict[str, Any],
    expected_fragment: str,
) -> None:
    """Missing/invalid rerank settings raise ConfigurationError without HTTP calls or fallback."""
    from memohub.core.rerank_client import RerankClient

    cfg = _make_rerank_settings(**overrides)

    def _forbid_http(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("HTTP transport must not be called when rerank config is invalid")

    client = RerankClient(cfg, transport=httpx.MockTransport(_forbid_http))

    with pytest.raises(ConfigurationError) as exc_info:
        client.validate_config()
    msg = str(exc_info.value)
    assert expected_fragment in msg
    assert "topsecretpass" not in msg
    assert cfg.llm_api_key not in msg
    assert cfg.embedding_api_key not in msg
    if cfg.rerank_api_key.strip():
        assert cfg.rerank_api_key not in msg

    # Even with empty documents, rerank() must fail fast on invalid configuration
    with pytest.raises(ConfigurationError):
        await client.rerank("query", [])


async def test_rerank_client_success_dedup_tiebreak_filtering_and_score_fallback() -> None:
    """RerankClient calls /rerank, filters bad indices, deduplicates max score, sorts (score,-i)."""
    from memohub.core.rerank_client import RerankClient

    cfg = _make_rerank_settings()
    seen_requests: list[tuple[str, str, dict[str, str], dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append((request.method, str(request.url), dict(request.headers), body))
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 2, "relevance_score": 0.80},
                    {"index": 0, "score": 0.80},  # fallback key + tie with idx 2 -> idx 0 wins
                    {"index": 1, "relevance_score": 0.40},
                    {"index": 1, "relevance_score": 0.95},  # duplicate idx -> keep max 0.95
                    {"index": -1, "relevance_score": 0.99},  # out-of-range negative -> drop
                    {"index": 99, "relevance_score": 0.99},  # out-of-range high -> drop
                    {"index": True, "relevance_score": 0.99},  # bool index -> drop
                ]
            },
        )

    client = RerankClient(cfg, transport=httpx.MockTransport(handler))
    assert client.model_name == "BAAI/bge-reranker-v2-m3"

    # Empty documents with valid config short-circuits without HTTP call
    assert await client.rerank("query", []) == []
    assert seen_requests == []

    ranked = await client.rerank(
        "python dependency manager",
        ["doc zero", "doc one", "doc two"],
        top_n=3,
    )
    assert ranked == [(1, 0.95), (0, 0.80), (2, 0.80)]

    assert len(seen_requests) == 1
    method, url, headers, payload = seen_requests[0]
    assert method == "POST"
    assert url == "https://rerank.example/v1/rerank"
    assert headers.get("authorization") == f"Bearer {cfg.rerank_api_key}"
    assert payload == {
        "model": "BAAI/bge-reranker-v2-m3",
        "query": "python dependency manager",
        "documents": ["doc zero", "doc one", "doc two"],
        "top_n": 3,
    }

    # Verify top_n slicing when provider returns more entries than requested top_n
    top_two = await client.rerank(
        "python dependency manager",
        ["doc zero", "doc one", "doc two"],
        top_n=2,
    )
    assert top_two == [(1, 0.95), (0, 0.80)]


async def test_rerank_client_redacts_api_key_on_http_500_timeout_and_malformed_body() -> None:
    """HTTP 500, timeout, transport error & malformed JSON raise sanitized RuntimeError."""
    from memohub.core.rerank_client import RerankClient

    secret = "sk-rerank-top-secret-leak-probe-888"
    cfg = _make_rerank_settings(rerank_api_key=secret)

    # 1. HTTP 500 echoing secret
    def http_500_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=f"Internal failure using key {secret}")

    client_500 = RerankClient(cfg, transport=httpx.MockTransport(http_500_handler))
    with pytest.raises(RuntimeError) as exc_500:
        await client_500.rerank("q", ["doc1"])
    assert secret not in str(exc_500.value)
    assert "[REDACTED]" in str(exc_500.value)
    assert exc_500.value.__cause__ is None

    # 2. Timeout echoing secret
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"Read timed out with {secret}", request=request)

    client_timeout = RerankClient(cfg, transport=httpx.MockTransport(timeout_handler))
    with pytest.raises(RuntimeError) as exc_timeout:
        await client_timeout.rerank("q", ["doc1"])
    assert secret not in str(exc_timeout.value)
    assert "[REDACTED]" in str(exc_timeout.value)
    assert exc_timeout.value.__cause__ is None

    # 2b. Transport error echoing secret
    def connect_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Connect failed with {secret}", request=request)

    client_conn = RerankClient(cfg, transport=httpx.MockTransport(connect_error_handler))
    with pytest.raises(RuntimeError) as exc_conn:
        await client_conn.rerank("q", ["doc1"])
    assert secret not in str(exc_conn.value)
    assert "[REDACTED]" in str(exc_conn.value)
    assert exc_conn.value.__cause__ is None

    # 3. Non-JSON 200 body echoing secret
    def non_json_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=f"<html>bad gateway {secret}</html>")

    client_non_json = RerankClient(cfg, transport=httpx.MockTransport(non_json_handler))
    with pytest.raises(RuntimeError) as exc_non_json:
        await client_non_json.rerank("q", ["doc1"])
    assert secret not in str(exc_non_json.value)
    assert exc_non_json.value.__cause__ is None

    # 4. Malformed JSON payloads (missing results / non-list / non-object entry)
    for bad_payload in (
        {"data": []},
        {"results": "not-a-list"},
        {"results": ["not-an-object"]},
        ["top-level-list"],
    ):
        def bad_handler(_request: httpx.Request, body: Any = bad_payload) -> httpx.Response:
            return httpx.Response(200, json=body)

        client_bad = RerankClient(cfg, transport=httpx.MockTransport(bad_handler))
        with pytest.raises(RuntimeError) as exc_bad:
            await client_bad.rerank("q", ["doc1"])
        assert secret not in str(exc_bad.value)
        assert exc_bad.value.__cause__ is None


async def test_rerank_client_loopback_bypasses_env_proxy_and_handles_cidr_no_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loopback URLs set trust_env=False; CIDR NO_PROXY fallback avoids httpx.InvalidURL."""
    from memohub.core.rerank_client import _create_async_client

    monkeypatch.setenv("HTTP_PROXY", "http://10.0.0.1:8888")
    monkeypatch.setenv("NO_PROXY", "::1/128,127.0.0.0/8")

    for loopback_url in (
        "http://127.0.0.1:8080/v1/rerank",
        "http://localhost:8080/v1/rerank",
        "http://[::1]:8080/v1/rerank",
    ):
        client = _create_async_client(loopback_url, timeout=10.0)
        try:
            assert client._trust_env is False
        finally:
            await client.aclose()

    real_async_client = httpx.AsyncClient
    calls: list[dict[str, Any]] = []

    def flaky_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        calls.append(dict(kwargs))
        if kwargs.get("trust_env") is True:
            raise httpx.InvalidURL("Invalid port in NO_PROXY CIDR ::1/128")
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("memohub.core.rerank_client.httpx.AsyncClient", flaky_async_client)
    monkeypatch.setenv("NO_PROXY", "::1/128,rerank.internal")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp:8080")

    fallback_client = _create_async_client("https://rerank.internal/v1/rerank", timeout=15.0)
    try:
        assert isinstance(fallback_client, real_async_client)
        assert any(c.get("trust_env") is True for c in calls)
        assert calls[-1].get("trust_env") is False
        assert "proxy" not in calls[-1]
    finally:
        await fallback_client.aclose()

"""Week 4 Task 2 TDD tests: OpenAPI 3.1 schema, Team Docker Compose, and Mem0 pagination."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

import memohub.api.app as app_module
from memohub import __version__
from memohub.api.app import app, get_engine, get_request_context
from memohub.cli import export_openapi_schema
from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.uri_projector import UriProjector
from memohub.models import RequestContext
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter
from tests.test_week2_acceptance import _header_request_context

REPO_ROOT = Path(__file__).resolve().parent.parent
OPENAPI_SNAPSHOT_PATH = REPO_ROOT / "docs" / "openapi.json"
COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"
DOCKERFILE_PATH = REPO_ROOT / "Dockerfile"
DOCKERIGNORE_PATH = REPO_ROOT / ".dockerignore"

_EXPECTED_TAGS = {
    "health",
    "memory-core",
    "profile",
    "uri",
    "governance",
    "personal-md",
    "slots",
    "events",
    "reviews",
    "graph",
    "dream",
    "reflect",
    "mem0-compat",
    "attachments",
    "connectors",
}

_EXPECTED_CORE_PATHS = {
    "/health",
    "/metrics",
    "/v1/spaces/{space_id}/config",
    "/v1/spaces/{space_id}/retain",
    "/v1/spaces/{space_id}/profile/{subject_id}",
    "/v1/personal/md/sync",
    "/v1/spaces/{space_id}/acl",
    "/v1/spaces/{space_id}/archive",
    "/v1/spaces/{space_id}/recall",
    "/v1/spaces/{space_id}/graph",
    "/v1/spaces/{space_id}/dream",
    "/v1/spaces/{space_id}/reflect",
    "/v1/spaces/{space_id}/slots/{slot_key}",
    "/v1/spaces/{space_id}/slots",
    "/v1/spaces/{space_id}/slots/{slot_key}:invalidate",
    "/v1/spaces/{space_id}/events",
    "/v1/spaces/{space_id}/reviews",
    "/v1/spaces/{space_id}/reviews/{review_id}",
    "/v1/spaces/{space_id}/reviews/{review_id}:approve",
    "/v1/spaces/{space_id}/reviews/{review_id}:reject",
    "/v1/spaces/{space_id}/reviews/{review_id}:cancel",
    "/v1/spaces/{space_id}/reviews/{review_id}:retract",
    "/v1/uri/ls",
    "/v1/uri/read",
    "/v1/uri/grep",
    "/v1/spaces/{space_id}/resources",
    "/v1/spaces/{space_id}/resources/{resource_id}",
    "/v1/spaces/{space_id}/tags",
    "/v1/memories/{memory_id}",
    "/v1/memories/{memory_id}/provenance",
    "/v1/memories/{memory_id}/revisions",
    "/v1/memories/{memory_id}:invalidate",
    "/v1/subjects/{subject_id}/erasure",
    "/v1/erasure-requests",
    "/v1/erasure-requests/{request_id}",
    "/v1/erasure-requests/{request_id}:verify",
    "/v1/tenants/{tenant_id}/quotas",
    "/v1/tenants/{tenant_id}/usage",
}

_EXPECTED_MEM0_PATHS = {
    "/compat/mem0/v1/ping",
    "/compat/mem0/v3/memories/add",
    "/compat/mem0/v1/memories",
    "/compat/mem0/v3/memories/search",
    "/compat/mem0/v1/memories/search",
    "/compat/mem0/v3/memories",
    "/compat/mem0/v1/memories/{memory_id}",
    "/compat/mem0/v1/memories/{memory_id}/history",
}

_EXPECTED_RESPONSE_SCHEMAS = {
    "HealthResponse",
    "UriListResponse",
    "UriReadResponse",
    "GrepRequest",
    "GrepMatch",
    "GrepResponse",
    "MemoryResource",
    "ResourceChunk",
    "ResourceListResponse",
    "ResourceDeleteResponse",
    "TagCountItem",
    "TagListResponse",
    "ParsedTimeWindow",
    "QueryIntentRoute",
    "InvalidateResponse",
    "EraseSubjectResponse",
    "MemorySlot",
    "SlotListResponse",
    "BusinessEventRequest",
    "BusinessEventResponse",
    "SpaceRecord",
    "ReviewItem",
    "ReviewListResponse",
    "EntityRecord",
    "MemoryLink",
    "GraphNodeSummary",
    "GraphQueryResponse",
    "DreamRequest",
    "DreamBucketSummary",
    "DreamResponse",
    "ReflectRequest",
    "ReflectCitation",
    "ReflectResponse",
    "ArchiveRequest",
    "ArchiveResponse",
    "ErasureImpactPreview",
    "PostScanVerificationResult",
    "DeletionCertificate",
    "ErasureRequestRecord",
    "ErasureExecuteRequest",
    "ErasureExecuteResponse",
    "ErasureRequestListResponse",
    "CertificateVerifyResponse",
    "TenantQuotaRecord",
    "TenantQuotaUpdateRequest",
    "UsageOperation",
    "UsageBreakdownItem",
    "TenantResourceUsage",
    "TenantUsageSummaryResponse",
    "ErrorResponse",
    "ConflictErrorResponse",
    "QuotaExceededErrorResponse",
    "WriteBlockedErrorResponse",
    "Mem0PingResponse",
    "Mem0AddResponse",
    "Mem0SearchResponse",
    "Mem0ListResponse",
    "Mem0PaginatedListResponse",
    "Mem0DeleteAllResponse",
    "Mem0MemoryItem",
    "Mem0RevisionItem",
    "Mem0DeleteResponse",
}


def _has_typed_json_schema(schema_obj: Any) -> bool:
    if not isinstance(schema_obj, dict) or not schema_obj:
        return False
    if "$ref" in schema_obj:
        return True
    if "anyOf" in schema_obj or "oneOf" in schema_obj:
        return True
    schema_type = schema_obj.get("type")
    if schema_type == "array":
        return _has_typed_json_schema(schema_obj.get("items"))
    if schema_type == "object":
        return bool(schema_obj.get("properties"))
    return schema_type in {"string", "integer", "number", "boolean"}


def test_openapi_schema_completeness_and_checked_in_snapshot_sync() -> None:
    """Verify app.openapi() documents every /v1/* and /compat/mem0/* route with summaries, tags,
    typed schemas, security schemes, zero trailing-slash duplicates, and matches docs/openapi.json.
    """
    schema = app.openapi()
    assert app.openapi() is schema

    assert schema["openapi"].startswith("3.1")
    info = schema["info"]
    assert info["title"] == "MemoHub Core API"
    assert info["version"] == __version__
    assert info.get("summary")
    assert info.get("description")

    declared_tags = {tag["name"]: tag for tag in schema.get("tags", [])}
    assert set(declared_tags.keys()) == _EXPECTED_TAGS
    for tag_name, tag_meta in declared_tags.items():
        assert tag_meta.get("description"), f"Tag {tag_name!r} missing description"

    components = schema.get("components", {})
    security_schemes = components.get("securitySchemes", {})
    assert security_schemes.get("BearerAuth", {}).get("type") == "http"
    assert security_schemes.get("BearerAuth", {}).get("scheme") == "bearer"
    assert security_schemes.get("Mem0TokenAuth", {}).get("type") == "apiKey"
    assert security_schemes.get("Mem0TokenAuth", {}).get("in") == "header"
    assert security_schemes.get("Mem0TokenAuth", {}).get("name") == "Authorization"

    component_schemas = components.get("schemas", {})
    missing_schemas = _EXPECTED_RESPONSE_SCHEMAS - set(component_schemas.keys())
    assert not missing_schemas, f"Missing OpenAPI schemas: {sorted(missing_schemas)}"

    paths = schema.get("paths", {})
    assert _EXPECTED_CORE_PATHS.issubset(paths.keys())
    assert _EXPECTED_MEM0_PATHS.issubset(paths.keys())
    assert not any(p != "/" and p.endswith("/") for p in paths), (
        "Trailing-slash duplicate routes must not appear in OpenAPI schema"
    )

    seen_operation_ids: set[str] = set()
    for path, path_item in paths.items():
        for method, operation in path_item.items():
            if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                continue
            op_id = operation.get("operationId")
            assert op_id and op_id not in seen_operation_ids, (
                f"Duplicate/missing operationId: {path}"
            )
            seen_operation_ids.add(op_id)

            op_tags = operation.get("tags", [])
            assert op_tags, f"{method.upper()} {path} missing OpenAPI tags"
            assert set(op_tags).issubset(_EXPECTED_TAGS), f"Unknown tag in {path}: {op_tags}"
            assert operation.get("summary"), f"{method.upper()} {path} missing summary"
            assert operation.get("description"), f"{method.upper()} {path} missing description"

            responses = operation.get("responses", {})
            success_codes = [c for c in responses if c.startswith("2")]
            assert success_codes, f"{method.upper()} {path} missing 2xx response"
            for code in success_codes:
                if path == "/metrics":
                    text_schema = (
                        responses[code].get("content", {}).get("text/plain", {}).get("schema")
                    )
                    assert _has_typed_json_schema(text_schema), (
                        f"{method.upper()} {path} ({code}) lacks typed text/plain schema: "
                        f"{text_schema}"
                    )
                elif path == "/v1/attachments/{attachment_id}/content":
                    bin_schema = (
                        responses[code]
                        .get("content", {})
                        .get("application/octet-stream", {})
                        .get("schema")
                    )
                    assert bin_schema == {"type": "string", "format": "binary"}, (
                        f"{method.upper()} {path} ({code}) lacks binary schema: {bin_schema}"
                    )
                else:
                    json_schema = (
                        responses[code].get("content", {}).get("application/json", {}).get("schema")
                    )
                    assert _has_typed_json_schema(json_schema), (
                        f"{method.upper()} {path} ({code}) lacks typed JSON schema: {json_schema}"
                    )

            if path.startswith("/v1/"):
                assert operation.get("security") == [{"BearerAuth": []}]
                assert "401" in responses
            elif path == "/metrics":
                assert operation.get("security") == [{"BearerAuth": []}]
                assert "401" in responses
                assert "403" in responses
            elif path.startswith("/compat/mem0/"):
                assert operation.get("security") == [{"BearerAuth": []}, {"Mem0TokenAuth": []}]
                assert "401" in responses
            elif path == "/health":
                assert not operation.get("security")

    assert "503" not in paths["/v1/spaces/{space_id}/retain"]["post"]["responses"]
    assert "503" not in paths["/compat/mem0/v1/memories"]["post"]["responses"]
    assert "503" not in paths["/compat/mem0/v3/memories/add"]["post"]["responses"]
    assert "503" in paths["/v1/spaces/{space_id}/recall"]["post"]["responses"]
    assert "503" in paths["/v1/spaces/{space_id}/reflect"]["post"]["responses"]
    assert "503" in paths["/v1/spaces/{space_id}/archive"]["post"]["responses"]
    assert "403" in paths["/v1/spaces/{space_id}/archive"]["post"]["responses"]
    assert "post" in paths["/v1/subjects/{subject_id}/erasure"]
    assert "delete" in paths["/v1/subjects/{subject_id}/erasure"]
    assert "503" in paths["/v1/subjects/{subject_id}/erasure"]["post"]["responses"]
    assert "403" in paths["/v1/subjects/{subject_id}/erasure"]["post"]["responses"]
    assert "404" in paths["/v1/erasure-requests/{request_id}"]["get"]["responses"]
    assert "404" in paths["/v1/erasure-requests/{request_id}:verify"]["post"]["responses"]
    assert "get" in paths["/v1/tenants/{tenant_id}/quotas"]
    assert "put" in paths["/v1/tenants/{tenant_id}/quotas"]
    assert "403" in paths["/v1/tenants/{tenant_id}/quotas"]["get"]["responses"]
    assert "403" in paths["/v1/tenants/{tenant_id}/quotas"]["put"]["responses"]
    assert "403" in paths["/v1/tenants/{tenant_id}/usage"]["get"]["responses"]
    assert "429" in paths["/v1/spaces/{space_id}/retain"]["post"]["responses"]
    assert "429" in paths["/v1/spaces/{space_id}/recall"]["post"]["responses"]
    assert "429" in paths["/v1/spaces/{space_id}/reflect"]["post"]["responses"]
    assert "429" in paths["/v1/spaces/{space_id}/dream"]["post"]["responses"]
    assert "503" in paths["/compat/mem0/v1/memories/search"]["post"]["responses"]
    assert "503" in paths["/compat/mem0/v3/memories/search"]["post"]["responses"]

    assert OPENAPI_SNAPSHOT_PATH.is_file(), f"Missing {OPENAPI_SNAPSHOT_PATH}"
    snapshot_text = OPENAPI_SNAPSHOT_PATH.read_text(encoding="utf-8")
    assert snapshot_text == f"{export_openapi_schema()}\n"

    app.dependency_overrides[get_engine] = lambda: object()
    try:
        with TestClient(app) as client:
            assert client.get("/openapi.json").json() == schema
            assert client.get("/docs").status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_docker_compose_uses_named_volume_only_and_team_stack() -> None:
    """Verify docker-compose.yml defines postgres (pgvector/pgvector:pg16 + memohub_pgdata +
    healthcheck), memohub-api (MEMOHUB_MODE=team + healthy postgres + healthcheck), and optional
    memohub-mcp (loopback-bound by default), with ZERO host bind mounts and PYTHONUTF8=1.
    """
    raw = COMPOSE_PATH.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    assert isinstance(doc, dict)

    top_volumes = doc.get("volumes", {})
    assert "memohub_pgdata" in top_volumes

    services = doc.get("services", {})
    assert {"postgres", "memohub-api", "memohub-mcp", "memohub-proxy"}.issubset(services.keys())

    pg = services["postgres"]
    assert pg["image"] == "pgvector/pgvector:pg16"
    assert pg["volumes"] == ["memohub_pgdata:/var/lib/postgresql/data"]
    assert "127.0.0.1:${MEMOHUB_PG_PORT:-5432}:5432" in pg["ports"]
    assert "pg_isready" in " ".join(pg["healthcheck"]["test"])
    assert "POSTGRES_USER" in pg["environment"]
    assert "POSTGRES_PASSWORD" in pg["environment"]
    assert "POSTGRES_DB" in pg["environment"]

    api = services["memohub-api"]
    assert api.get("build") == "."
    assert api["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert not api.get("volumes"), "memohub-api must not mount host volumes"
    api_env = api["environment"]
    assert str(api_env["PYTHONUTF8"]) == "1"
    assert api_env["MEMOHUB_MODE"] == "team"
    assert api_env["MEMOHUB_HOST"] == "0.0.0.0"
    assert str(api_env["MEMOHUB_PORT"]) == "8765"
    assert "@postgres:5432/" in api_env["MEMOHUB_POSTGRES_DSN"]
    for env_key in (
        "MEMOHUB_API_KEY",
        "MEMOHUB_LLM_BASE_URL",
        "MEMOHUB_LLM_API_KEY",
        "MEMOHUB_LLM_MODEL",
        "MEMOHUB_EMBEDDING_BASE_URL",
        "MEMOHUB_EMBEDDING_API_KEY",
        "MEMOHUB_EMBEDDING_MODEL",
        "MEMOHUB_EMBEDDING_DIM",
        "MEMOHUB_MODEL_PRICING_JSON",
    ):
        assert env_key in api_env, f"Missing {env_key} in memohub-api environment"
    assert (
        api_env["MEMOHUB_API_KEY"]
        == "${MEMOHUB_API_KEY:?Set MEMOHUB_API_KEY in .env before starting team Compose stack}"
    )
    assert "127.0.0.1:${MEMOHUB_PORT:-8765}:8765" in api["ports"]
    assert "127.0.0.1:8765/health" in " ".join(api["healthcheck"]["test"])

    mcp = services["memohub-mcp"]
    assert mcp.get("build") == "."
    assert mcp.get("profiles") == ["mcp"]
    assert mcp["depends_on"]["memohub-api"]["condition"] == "service_healthy"
    assert not mcp.get("volumes"), "memohub-mcp must not mount host volumes"
    cmd_str = " ".join(mcp["command"])
    assert "memohub-mcp" in cmd_str
    assert "--transport streamable-http" in cmd_str
    assert "--host 0.0.0.0" in cmd_str
    assert "--port 8766" in cmd_str
    assert "--path /mcp" in cmd_str
    mcp_env = mcp["environment"]
    assert str(mcp_env["PYTHONUTF8"]) == "1"
    assert mcp_env["MEMOHUB_URL"] == "http://memohub-api:8765"
    for env_key in ("MEMOHUB_API_KEY", "MEMOHUB_TENANT_ID", "MEMOHUB_SPACE_ID", "MEMOHUB_USER_ID"):
        assert env_key in mcp_env, f"Missing {env_key} in memohub-mcp environment"
    assert (
        mcp_env["MEMOHUB_API_KEY"]
        == "${MEMOHUB_API_KEY:?Set MEMOHUB_API_KEY in .env before starting team Compose stack}"
    )
    assert "127.0.0.1:${MEMOHUB_MCP_PORT:-8766}:8766" in mcp["ports"]

    proxy = services["memohub-proxy"]
    assert proxy.get("build") == "."
    assert proxy.get("profiles") == ["proxy"]
    assert proxy.get("restart") == "unless-stopped"
    assert proxy["depends_on"]["memohub-api"]["condition"] == "service_healthy"
    assert not proxy.get("volumes"), "memohub-proxy must not mount host volumes"
    proxy_cmd = " ".join(proxy["command"])
    assert "memohub-proxy" in proxy_cmd
    assert "--host 0.0.0.0" in proxy_cmd
    assert "--port 8767" in proxy_cmd
    proxy_env = proxy["environment"]
    assert str(proxy_env["PYTHONUTF8"]) == "1"
    assert proxy_env["MEMOHUB_URL"] == "http://memohub-api:8765"
    assert (
        proxy_env["MEMOHUB_API_KEY"]
        == "${MEMOHUB_API_KEY:?Set MEMOHUB_API_KEY in .env before starting team Compose stack}"
    )
    for env_key in (
        "MEMOHUB_PROXY_TENANT_ID",
        "MEMOHUB_PROXY_SPACE_ID",
        "MEMOHUB_PROXY_USER_ID",
        "MEMOHUB_PROXY_AGENT_ID",
        "MEMOHUB_PROXY_OPENAI_UPSTREAM",
        "MEMOHUB_PROXY_ANTHROPIC_UPSTREAM",
        "MEMOHUB_PROXY_ALLOWED_UPSTREAM_HOSTS",
        "MEMOHUB_PROXY_RECALL_TIMEOUT_MS",
    ):
        assert env_key in proxy_env, f"Missing {env_key} in memohub-proxy environment"
    assert "127.0.0.1:${MEMOHUB_PROXY_PORT:-8767}:8767" in proxy["ports"]

    # .env.example documents MEMOHUB_PROXY_* variables without plaintext secrets
    env_example_text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for required_var in (
        "MEMOHUB_PROXY_HOST",
        "MEMOHUB_PROXY_PORT",
        "MEMOHUB_PROXY_OPENAI_UPSTREAM",
        "MEMOHUB_PROXY_ANTHROPIC_UPSTREAM",
        "MEMOHUB_PROXY_ALLOWED_UPSTREAM_HOSTS",
        "MEMOHUB_PROXY_RECALL_TIMEOUT_MS",
    ):
        assert required_var in env_example_text, f"Missing {required_var} in .env.example"

    # Strictly zero host bind mounts anywhere
    allowed_named_volumes = {"memohub_pgdata", "memohub_redisdata", "memohub_miniodata"}
    for svc_name, svc in services.items():
        for vol in svc.get("volumes", []):
            src_part = vol.split(":", 1)[0] if isinstance(vol, str) else vol.get("source", "")
            assert src_part in allowed_named_volumes and src_part in top_volumes, (
                f"Host/unexpected volume in {svc_name}: {vol}"
            )
    assert not re.search(r"(?im)(?:^\s*-\s*['\"]?(?:\.|[/\\]|[a-z]:[/\\]|/users))", raw)


def test_dockerfile_and_dockerignore_security_and_utf8_hygiene() -> None:
    """Verify Dockerfile sets PYTHONUTF8=1, uses Python 3.12, runs as non-root user,
    and .dockerignore excludes .env, data/, *.db, .venv/, .git/.
    """
    dockerfile = DOCKERFILE_PATH.read_text(encoding="utf-8")
    assert re.search(r"(?m)^FROM\s+python:3\.12-slim\b", dockerfile)
    assert "PYTHONUTF8=1" in dockerfile
    assert "PYTHONDONTWRITEBYTECODE=1" in dockerfile
    assert "PYTHONUNBUFFERED=1" in dockerfile
    assert "uv" in dockerfile
    assert "--extra team" in dockerfile
    for required_copy in ("pyproject.toml", "uv.lock", "README.md", "src"):
        assert required_copy in dockerfile
    assert re.search(r"(?m)^USER\s+memohub\b", dockerfile)
    assert re.search(r"(?m)^EXPOSE\s+8765\b", dockerfile)
    assert 'CMD ["memohub-api"]' in dockerfile

    dockerignore = DOCKERIGNORE_PATH.read_text(encoding="utf-8")
    ignore_lines = {ln.strip() for ln in dockerignore.splitlines() if ln.strip()}
    for required_pattern in (
        ".git",
        ".venv",
        ".env",
        ".env.*",
        "!.env.example",
        "data/",
        "*.db",
        "*.db-*",
        ".pytest_cache",
        ".ruff_cache",
        ".superpowers",
        "__pycache__",
        "*.pyc",
        "tests/",
        "docs/superpowers/",
    ):
        assert required_pattern in ignore_lines, (
            f"Missing .dockerignore pattern: {required_pattern}"
        )


def test_mem0_pagination_clamps_previous_on_empty_out_of_range_page(tmp_path: Path) -> None:
    """Verify requesting page=5 on empty/short list clamps previous instead of returning page=4."""
    cfg = Settings(
        _env_file=None,
        mode="personal",
        embedding_dim=16,
        buffer_turns=20,
        md_export_dir=str(tmp_path / "md"),
        enable_md_projection=False,
    )
    repo = SqliteRepository(str(tmp_path / "mem0_page.db"), embedding_dim=16)
    asyncio.run(repo.init_schema())
    engine = MemoHubEngine(
        cfg,
        repo,
        WriteGuard(block_prompt_injection=True),
        FakeModelRouter(dim=16),
        UriProjector(str(tmp_path / "md"), enable_local_md=False),
    )
    alice_headers = {"X-Tenant-Id": "t_page", "X-User-Id": "alice", "X-Agent-Id": "claude"}
    alice_ctx = RequestContext(
        tenant_id="t_page", user_id="alice", agent_id="claude", roles=["owner"]
    )

    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_request_context] = _header_request_context
    try:
        with TestClient(app, follow_redirects=False) as client:
            client.portal.call(engine.start)
            try:
                # 1. Empty list -> page=5 must return previous=None, next=None, count=0
                empty_v1 = client.get(
                    "/compat/mem0/v1/memories",
                    headers=alice_headers,
                    params={"user_id": "alice", "page": 5, "page_size": 10},
                )
                assert empty_v1.status_code == 200
                assert empty_v1.json() == {
                    "count": 0,
                    "next": None,
                    "previous": None,
                    "results": [],
                }

                empty_v3 = client.post(
                    "/compat/mem0/v3/memories",
                    headers=alice_headers,
                    json={"user_id": "alice", "page": 5, "page_size": 10},
                )
                assert empty_v3.status_code == 200
                assert empty_v3.json() == {
                    "count": 0,
                    "next": None,
                    "previous": None,
                    "results": [],
                }

                # Unpaginated list omits pagination keys cleanly
                unpaginated = client.get(
                    "/compat/mem0/v1/memories",
                    headers=alice_headers,
                    params={"user_id": "alice"},
                )
                assert unpaginated.status_code == 200
                assert unpaginated.json() == {"results": []}

                # 2. Seed 2 memories -> short list page=5 clamps previous to last valid page
                for idx in (1, 2):
                    add_resp = client.post(
                        "/compat/mem0/v1/memories",
                        headers=alice_headers,
                        json={"messages": f"偏好条目 {idx}", "user_id": "alice"},
                    )
                    assert add_resp.status_code == 200
                flushed = client.portal.call(
                    engine.flush_buffer, alice_ctx, "personal:alice", "alice"
                )
                assert flushed == 2

                short_single_page = client.get(
                    "/compat/mem0/v1/memories",
                    headers=alice_headers,
                    params={"user_id": "alice", "page": 5, "page_size": 10},
                )
                assert short_single_page.status_code == 200
                body_10 = short_single_page.json()
                assert body_10["count"] == 2
                assert body_10["next"] is None
                assert body_10["previous"] == "?page=1&page_size=10"
                assert body_10["results"] == []

                short_two_pages = client.post(
                    "/compat/mem0/v3/memories",
                    headers=alice_headers,
                    json={"user_id": "alice", "page": 5, "page_size": 1},
                )
                assert short_two_pages.status_code == 200
                body_1 = short_two_pages.json()
                assert body_1["count"] == 2
                assert body_1["next"] is None
                assert body_1["previous"] == "?page=2&page_size=1"
                assert body_1["results"] == []

                valid_p2 = client.get(
                    "/compat/mem0/v1/memories",
                    headers=alice_headers,
                    params={"user_id": "alice", "page": 2, "page_size": 1},
                )
                assert valid_p2.status_code == 200
                assert valid_p2.json()["previous"] == "?page=1&page_size=1"
                assert valid_p2.json()["next"] is None
                assert len(valid_p2.json()["results"]) == 1
            finally:
                client.portal.call(engine.stop)
    finally:
        app.dependency_overrides.clear()
        asyncio.run(repo.close())


def _run_isolated_extra_probe(
    tmp_path: Path,
    *,
    blocked_roots: tuple[str, ...],
    mode: str,
    expected_repo_cls: str,
    blocked_repo_attr: str,
    blocked_repo_module: str,
) -> None:
    """Spawn a fresh UTF-8 Python process with optional driver imports blocked at sys.meta_path."""
    script = f"""
import importlib.abc
import sys

BLOCKED = set({list(blocked_roots)!r})

class _DriverBlocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        root = fullname.split(".", 1)[0]
        if root in BLOCKED:
            raise ModuleNotFoundError(f"Blocked optional driver {{fullname!r}}", name=fullname)
        return None

sys.meta_path.insert(0, _DriverBlocker())

import memohub.api.app as app_module
schema = app_module.app.openapi()
assert "/health" in schema["paths"]
assert "/v1/spaces/{{space_id}}/retain" in schema["paths"]
assert {blocked_repo_module!r} not in sys.modules

engine = app_module._create_engine()
assert type(engine.repo).__name__ == {expected_repo_cls!r}
assert {blocked_repo_module!r} not in sys.modules
for pkg in BLOCKED:
    assert not any(m == pkg or m.startswith(pkg + ".") for m in sys.modules), pkg

import memohub.storage as storage_pkg
from memohub.storage import StorageRepository
assert StorageRepository is not None
assert getattr(storage_pkg, {expected_repo_cls!r}).__name__ == {expected_repo_cls!r}
assert {blocked_repo_module!r} not in sys.modules

try:
    getattr(storage_pkg, "NonExistentRepository")
except AttributeError:
    pass
else:
    raise AssertionError("Expected AttributeError for unknown storage attribute")

try:
    getattr(storage_pkg, {blocked_repo_attr!r})
except ModuleNotFoundError:
    pass
else:
    raise AssertionError("Expected ModuleNotFoundError when lazily importing blocked repo")
"""
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("MEMOHUB_"):
            del env[key]
    env["PYTHONUTF8"] = "1"
    env["MEMOHUB_MODE"] = mode
    env["MEMOHUB_POSTGRES_DSN"] = "postgresql://memohub:memohub@127.0.0.1:5432/memohub"
    env["MEMOHUB_SQLITE_PATH"] = str(tmp_path / "isolated.db")
    env["MEMOHUB_MD_EXPORT_DIR"] = str(tmp_path / "md")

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
        f"Isolated {mode} boot failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


def test_team_mode_boots_without_sqlite_vec_via_lazy_storage_imports(tmp_path: Path) -> None:
    """Simulate `--extra team` Docker container (sqlite_vec absent): app & engine boot cleanly."""
    _run_isolated_extra_probe(
        tmp_path,
        blocked_roots=("sqlite_vec",),
        mode="team",
        expected_repo_cls="PostgresRepository",
        blocked_repo_attr="SqliteRepository",
        blocked_repo_module="memohub.storage.sqlite_repo",
    )


def test_personal_mode_boots_without_psycopg_or_pgvector_via_lazy_storage_imports(
    tmp_path: Path,
) -> None:
    """Simulate `--extra personal`-only install (psycopg/pgvector absent): clean app boot."""
    _run_isolated_extra_probe(
        tmp_path,
        blocked_roots=("psycopg", "psycopg_pool", "pgvector", "redis"),
        mode="personal",
        expected_repo_cls="SqliteRepository",
        blocked_repo_attr="PostgresRepository",
        blocked_repo_module="memohub.storage.postgres_repo",
    )


def test_team_mode_get_request_context_normalizes_whitespace_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whitespace-only MEMOHUB_API_KEY disables Bearer auth; padded keys compare stripped."""
    from memohub.models import UserProfile

    class _DummyEngine:
        async def get_profile(
            self, ctx: RequestContext, space_id: str, subject_id: str
        ) -> UserProfile:
            return UserProfile(tenant_id=ctx.tenant_id, space_id=space_id, subject_id=subject_id)

    monkeypatch.setattr(app_module.settings, "mode", "team")
    app.dependency_overrides[get_engine] = lambda: _DummyEngine()
    try:
        with TestClient(app, follow_redirects=False) as client:
            monkeypatch.setattr(app_module.settings, "api_key", "   \t ")
            assert client.get("/compat/mem0/v1/ping").status_code == 200
            assert client.get("/v1/spaces/personal:owner/profile/owner").status_code == 200

            monkeypatch.setattr(app_module.settings, "api_key", "  secret-team-key \n")
            assert client.get("/compat/mem0/v1/ping").status_code == 401
            assert client.get("/v1/spaces/personal:owner/profile/owner").status_code == 401
            assert (
                client.get(
                    "/compat/mem0/v1/ping",
                    headers={"Authorization": "Bearer   secret-team-key \n"},
                ).status_code
                == 401
            )
            assert (
                client.get(
                    "/v1/spaces/personal:owner/profile/owner",
                    headers={"Authorization": "Bearer secret-team-key"},
                ).status_code
                == 200
            )
            assert (
                client.get(
                    "/compat/mem0/v1/ping",
                    headers={"Authorization": "Token secret-team-key"},
                ).status_code
                == 200
            )
    finally:
        app.dependency_overrides.clear()

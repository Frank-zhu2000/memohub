"""Offline deterministic TDD & live-ASGI E2E suite for GitHub & Feishu connectors (v1.2-M3)."""

from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote

import httpx
import pytest
from httpx import ASGITransport

from memohub.api.app import app, get_engine
from memohub.config import Settings
from memohub.connectors import (
    ConnectorConnectionConfig,
    ConnectorHttpError,
    FeishuSyncConfig,
    FeishuSyncConnector,
    FeishuSyncReport,
    GitHubSyncConfig,
    GitHubSyncConnector,
    GitHubSyncReport,
    MemoHubConnectorClient,
)
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.uri_projector import UriProjector
from memohub.exceptions import ConfigurationError, InvalidInputError
from memohub.models import RecallRequest, RequestContext, Visibility
from memohub.storage.sqlite_repo import SqliteRepository
from tests.conftest import FakeModelRouter


async def _make_live_engine(
    tmp_path: Path,
) -> tuple[MemoHubEngine, SqliteRepository, FakeModelRouter]:
    cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(tmp_path / "memohub.db"),
        md_export_dir=str(tmp_path / "md"),
        attachment_dir=str(tmp_path / "attachments"),
        embedding_dim=16,
    )
    storage = SqliteRepository(cfg.sqlite_path, embedding_dim=cfg.embedding_dim)
    await storage.init_schema()
    router = FakeModelRouter(dim=cfg.embedding_dim)
    engine = MemoHubEngine(
        cfg=cfg,
        repo=storage,
        guard=WriteGuard(block_prompt_injection=True),
        router=router,
        projector=UriProjector(cfg.md_export_dir, enable_local_md=True),
    )
    return engine, storage, router


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _read_connector_row_from_sqlite(db_path: Path, connector_id: str) -> tuple[str | None, str]:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT credential_ref, config_json FROM sync_connectors WHERE id = ?",
            (connector_id,),
        ).fetchone()
        assert row is not None, f"Connector {connector_id} not found in SQLite"
        return row[0], str(row[1])
    finally:
        conn.close()


# ── GitHub Live-ASGI E2E Lifecycle Tests ─────────────────────────────────────


async def test_github_connector_e2e_sync_etag_304_edit_tombstone_and_exclusions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full GitHub sync -> 304/SHA-256 skip -> edit replacement -> deletion tombstone via ASGI."""
    gh_token = "ghp_super_secret_token_never_persist_9988"
    monkeypatch.setenv("TEST_GH_TOKEN", gh_token)

    state: dict[str, Any] = {
        "issues": [
            {
                "number": 101,
                "title": "Fix WAL checkpoint stall",
                "state": "open",
                "body": "OLD_GH_ISSUE_MARKER_ALPHA: checkpoint blocks readers under high load.",
                "user": {"login": "alice"},
                "labels": [{"name": "bug"}, {"name": "storage"}],
                "html_url": "https://github.com/acme/memohub-demo/issues/101",
                "created_at": "2026-06-01T08:00:00Z",
                "updated_at": "2026-06-01T09:00:00Z",
            },
            # Real GitHub /issues includes PRs with a "pull_request" key — MUST NOT duplicate!
            {
                "number": 202,
                "title": "Add bi-temporal index",
                "state": "closed",
                "body": "Included in /issues payload as PR stub",
                "pull_request": {"url": "https://api.github.com/repos/acme/memohub-demo/pulls/202"},
                "user": {"login": "bob"},
                "html_url": "https://github.com/acme/memohub-demo/pull/202",
                "updated_at": "2026-06-02T10:00:00Z",
            },
        ],
        "pulls": [
            {
                "number": 202,
                "title": "Add bi-temporal index",
                "state": "closed",
                "merged_at": "2026-06-02T10:00:00Z",
                "draft": False,
                "body": "PR_MARKER_BETA: speeds up as_of replay queries by 10x.",
                "user": {"login": "bob"},
                "head": {"ref": "feat/bitemporal-idx"},
                "base": {"ref": "main"},
                "labels": [{"name": "performance"}],
                "html_url": "https://github.com/acme/memohub-demo/pull/202",
                "updated_at": "2026-06-02T10:00:00Z",
            },
        ],
        "docs": {
            "README.md": {
                "text": "# Demo Repo\n\nREADME_MARKER_GAMMA: quickstart documentation.\n",
                "etag": '"etag-readme-v1"',
                "sha": "sha_readme_1",
            },
            "docs/架构设计.md": {
                "text": "# 架构设计\n\nOLD_GH_DOC_MARKER_DELTA: 双模存储与四档 ACL。\n",
                "etag": '"etag-arch-v1"',
                "sha": "sha_arch_1",
            },
        },
        "extra_tree": [
            {"path": ".env", "type": "blob", "sha": "s1", "size": 32},
            {"path": "docs/.env.prod", "type": "blob", "sha": "s2", "size": 32},
            {"path": "docs/tls.key", "type": "blob", "sha": "s3", "size": 64},
            {"path": "docs/cert.pem", "type": "blob", "sha": "s4", "size": 64},
            {"path": "docs/diagram.png", "type": "blob", "sha": "s5", "size": 128},
            {"path": "docs/huge.md", "type": "blob", "sha": "s6", "size": 99_999_999},
            {"path": "src/app.py", "type": "blob", "sha": "s7", "size": 100},
        ],
        "if_none_match_seen": [],
        "doc_304_count": 0,
    }

    def gh_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == f"Bearer {gh_token}"
        path = unquote(request.url.path)
        qs = parse_qs(request.url.query.decode("utf-8"))

        if path == "/repos/acme/memohub-demo/issues":
            page = int(qs.get("page", ["1"])[0])
            return httpx.Response(200, json=state["issues"] if page == 1 else [])

        if path == "/repos/acme/memohub-demo/pulls":
            page = int(qs.get("page", ["1"])[0])
            return httpx.Response(200, json=state["pulls"] if page == 1 else [])

        if path == "/repos/acme/memohub-demo/git/trees/main":
            tree_entries = [
                {
                    "path": rel_path,
                    "type": "blob",
                    "sha": meta["sha"],
                    "size": len(meta["text"].encode("utf-8")),
                }
                for rel_path, meta in state["docs"].items()
            ] + list(state["extra_tree"])
            return httpx.Response(200, json={"tree": tree_entries, "truncated": False})

        prefix = "/repos/acme/memohub-demo/contents/"
        if path.startswith(prefix):
            rel_path = path[len(prefix) :]
            assert qs.get("ref") == ["main"]
            meta = state["docs"].get(rel_path)
            if meta is None:
                return httpx.Response(404, json={"message": "Not Found"})
            inm = request.headers.get("if-none-match")
            if inm:
                state["if_none_match_seen"].append((rel_path, inm))
                if inm == meta["etag"]:
                    state["doc_304_count"] += 1
                    return httpx.Response(304, headers={"ETag": meta["etag"]})
            return httpx.Response(
                200,
                headers={"ETag": meta["etag"]},
                json={
                    "name": rel_path.rsplit("/", 1)[-1],
                    "path": rel_path,
                    "sha": meta["sha"],
                    "encoding": "base64",
                    "content": _b64(meta["text"]),
                    "html_url": f"https://github.com/acme/memohub-demo/blob/main/{rel_path}",
                },
            )

        return httpx.Response(404, json={"message": f"Unhandled GitHub route {path}"})

    db_dir = tmp_path / "gh_db"
    engine, storage, _ = await _make_live_engine(db_dir)
    app.dependency_overrides[get_engine] = lambda: engine
    ctx = RequestContext(tenant_id="local", user_id="owner", roles=["owner"])
    try:
        async with MemoHubConnectorClient(
            ConnectorConnectionConfig(base_url="http://testserver"),
            transport=ASGITransport(app=app),
        ) as mh_client:
            cfg = GitHubSyncConfig(
                owner="acme",
                repo_name="memohub-demo",
                space_id="personal:owner",
                visibility=Visibility.PRIVATE,
                credential_ref="env:TEST_GH_TOKEN",
                tags=("eng",),
            )
            async with GitHubSyncConnector(
                mh_client,
                cfg,
                upstream_transport=httpx.MockTransport(gh_handler),
            ) as connector:
                # 1. Full initial sync: 1 issue + 1 PR + 2 docs = 4 ingested (secrets skipped)
                r1 = await connector.sync_once()
                assert isinstance(r1, GitHubSyncReport)
                assert r1.ingested == 4
                assert r1.updated == 0
                assert r1.skipped == 0
                assert r1.tombstoned == 0
                assert r1.errors == []
                assert r1.to_dict()["ingested"] == 4

                # Verify DB has zero plaintext token & exact env ref
                cred_ref, cfg_json = _read_connector_row_from_sqlite(
                    db_dir / "memohub.db", r1.connector_id
                )
                assert cred_ref == "env:TEST_GH_TOKEN"
                assert gh_token not in cfg_json
                parsed_cfg = json.loads(cfg_json)
                assert parsed_cfg["owner"] == "acme"
                assert parsed_cfg["repo_name"] == "memohub-demo"

                # Verify all 4 deterministic external_ids exist as active cursors
                cursors = await mh_client.list_active_cursors(r1.connector_id)
                ext_ids = {c["external_id"] for c in cursors}
                assert ext_ids == {
                    "github:issue:101",
                    "github:pr:202",
                    "github:doc:README.md",
                    "github:doc:docs/架构设计.md",
                }

                # Verify hybrid recall finds Issue, PR, and Chinese Doc
                for marker in (
                    "OLD_GH_ISSUE_MARKER_ALPHA",
                    "PR_MARKER_BETA",
                    "README_MARKER_GAMMA",
                    "OLD_GH_DOC_MARKER_DELTA",
                ):
                    rec = await engine.recall(
                        ctx,
                        "personal:owner",
                        RecallRequest(query=marker, search_mode="hybrid"),
                    )
                    assert any(marker in c.text for c in rec.resource_chunks), marker

                # 2. Unchanged incremental re-sync: Docs hit 304 ETag, Issue & PR hit SHA-256 skip
                r2 = await connector.sync_once()
                assert r2.ingested == 0
                assert r2.updated == 0
                assert r2.skipped == 4
                assert r2.tombstoned == 0
                assert r2.errors == []
                assert state["doc_304_count"] == 2
                assert ("docs/架构设计.md", '"etag-arch-v1"') in state["if_none_match_seen"]

                # 3. Edit 1 doc + 1 issue -> updated == 2, old resource cleaned up, new recalled
                state["docs"]["docs/架构设计.md"] = {
                    "text": "# 架构设计 v2\n\nNEW_GH_DOC_MARKER_EPSILON: 增量游标更新。\n",
                    "etag": '"etag-arch-v2"',
                    "sha": "sha_arch_2",
                }
                state["issues"][0]["body"] = "NEW_GH_ISSUE_MARKER_ZETA: fixed with checkpoint lock."
                state["issues"][0]["updated_at"] = "2026-06-03T12:00:00Z"

                r3 = await connector.sync_once()
                assert r3.ingested == 0
                assert r3.updated == 2
                assert r3.skipped == 2
                assert r3.tombstoned == 0
                assert r3.errors == []

                rec_old_doc = await engine.recall(
                    ctx,
                    "personal:owner",
                    RecallRequest(query="OLD_GH_DOC_MARKER_DELTA", search_mode="hybrid"),
                )
                assert not any(
                    "OLD_GH_DOC_MARKER_DELTA" in c.text for c in rec_old_doc.resource_chunks
                )
                rec_new_doc = await engine.recall(
                    ctx,
                    "personal:owner",
                    RecallRequest(query="NEW_GH_DOC_MARKER_EPSILON", search_mode="hybrid"),
                )
                assert any(
                    "NEW_GH_DOC_MARKER_EPSILON" in c.text for c in rec_new_doc.resource_chunks
                )
                rec_old_issue = await engine.recall(
                    ctx,
                    "personal:owner",
                    RecallRequest(query="OLD_GH_ISSUE_MARKER_ALPHA", search_mode="hybrid"),
                )
                assert not any(
                    "OLD_GH_ISSUE_MARKER_ALPHA" in c.text for c in rec_old_issue.resource_chunks
                )
                rec_new_issue = await engine.recall(
                    ctx,
                    "personal:owner",
                    RecallRequest(query="NEW_GH_ISSUE_MARKER_ZETA", search_mode="hybrid"),
                )
                assert any(
                    "NEW_GH_ISSUE_MARKER_ZETA" in c.text for c in rec_new_issue.resource_chunks
                )

                # 4. Delete README.md and Issue #101 upstream -> :tombstone -> zero recall!
                del state["docs"]["README.md"]
                state["issues"] = [state["issues"][1]]  # Only PR stub remains

                r4 = await connector.sync_once()
                assert r4.ingested == 0
                assert r4.updated == 0
                assert r4.skipped == 2
                assert r4.tombstoned == 2
                assert r4.errors == []

                for deleted_marker in ("README_MARKER_GAMMA", "NEW_GH_ISSUE_MARKER_ZETA"):
                    rec_del = await engine.recall(
                        ctx,
                        "personal:owner",
                        RecallRequest(query=deleted_marker, search_mode="hybrid"),
                    )
                    assert not any(
                        deleted_marker in c.text for c in rec_del.resource_chunks
                    ), deleted_marker

                # Surviving PR & edited doc remain recallable
                rec_surv = await engine.recall(
                    ctx,
                    "personal:owner",
                    RecallRequest(query="PR_MARKER_BETA", search_mode="hybrid"),
                )
                assert any("PR_MARKER_BETA" in c.text for c in rec_surv.resource_chunks)
    finally:
        app.dependency_overrides.clear()
        await engine.stop()
        await engine.aclose()
        await storage.close()


# ── Feishu Live-ASGI E2E Lifecycle Tests ─────────────────────────────────────


async def test_feishu_connector_e2e_auth_drive_wiki_edit_and_tombstone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Feishu tenant token exchange + Drive + Wiki nested sync -> skip -> edit -> tombstone."""
    app_id = "cli_test_app_id_123456"
    app_secret = "fs_super_secret_never_persist_7766"
    tenant_token = "t-g104_live_tenant_access_token_8899"
    monkeypatch.setenv("TEST_FS_APP_ID", app_id)
    monkeypatch.setenv("TEST_FS_APP_SECRET", app_secret)

    state: dict[str, Any] = {
        "auth_calls": 0,
        "drive_files": [
            {
                "token": "doxcnDrive01",
                "name": "研发规范文档",
                "type": "docx",
                "url": "https://example.feishu.cn/docx/doxcnDrive01",
                "modified_time": "1717200000",
            },
            # Non-docx entries (sheet/folder) MUST be filtered out
            {
                "token": "shtcnIgnore01",
                "name": "Budget Sheet",
                "type": "sheet",
            },
        ],
        "wiki_root_nodes": [
            {
                "node_token": "wikcnRoot01",
                "obj_token": "doxcnWiki01",
                "obj_type": "docx",
                "title": "团队知识库首页",
                "obj_edit_time": "1717203600",
                "has_child": True,
            },
            {
                "node_token": "wikcnBit01",
                "obj_token": "bascnBit01",
                "obj_type": "bitable",
                "title": "Ignore Bitable",
                "has_child": False,
            },
        ],
        "wiki_child_nodes": {
            "wikcnRoot01": [
                {
                    "node_token": "wikcnChild01",
                    "obj_token": "doxcnWikiChild01",
                    "obj_type": "doc",
                    "title": "发版检查清单",
                    "obj_edit_time": "1717207200",
                    "has_child": False,
                },
            ],
        },
        "doc_contents": {
            "doxcnDrive01": ("OLD_FS_DRIVE_ALPHA: 所有 PR 必须通过 CI 门禁。", "1"),
            "doxcnWiki01": ("FS_WIKI_ROOT_BETA: 欢迎阅读 MemoHub 团队手册。", "3"),
            "doxcnWikiChild01": ("FS_WIKI_CHILD_GAMMA: 发布前执行零残留检查。", "2"),
        },
    }

    def feishu_handler(request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        qs = parse_qs(request.url.query.decode("utf-8"))

        if request.method == "POST" and path == "/open-apis/auth/v3/tenant_access_token/internal":
            state["auth_calls"] += 1
            body = json.loads(request.content.decode("utf-8"))
            assert body == {"app_id": app_id, "app_secret": app_secret}
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "msg": "ok",
                    "tenant_access_token": tenant_token,
                    "expire": 7200,
                },
            )

        assert request.headers.get("authorization") == f"Bearer {tenant_token}"

        if request.method == "GET" and path == "/open-apis/drive/v1/files":
            assert qs.get("folder_token") == ["fldcnEngRoot"]
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "msg": "success",
                    "data": {
                        "files": list(state["drive_files"]),
                        "has_more": False,
                        "next_page_token": "",
                    },
                },
            )

        if request.method == "GET" and path == "/open-apis/wiki/v2/spaces/739001122/nodes":
            parent = qs.get("parent_node_token", [None])[0]
            items = (
                list(state["wiki_root_nodes"])
                if parent is None
                else list(state["wiki_child_nodes"].get(parent, []))
            )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "msg": "success",
                    "data": {
                        "items": items,
                        "has_more": False,
                        "page_token": "",
                    },
                },
            )

        if (
            request.method == "GET"
            and path.startswith("/open-apis/docx/v1/documents/")
            and path.endswith("/raw_content")
        ):
            doc_id = path[len("/open-apis/docx/v1/documents/") : -len("/raw_content")]
            entry = state["doc_contents"].get(doc_id)
            if entry is None:
                return httpx.Response(404, json={"code": 404, "msg": "not found"})
            content, rev = entry
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "msg": "success",
                    "data": {"content": content, "rev": rev},
                },
            )

        return httpx.Response(404, json={"code": 404, "msg": f"Unhandled Feishu route {path}"})

    db_dir = tmp_path / "fs_db"
    engine, storage, _ = await _make_live_engine(db_dir)
    app.dependency_overrides[get_engine] = lambda: engine
    ctx = RequestContext(tenant_id="local", user_id="owner", roles=["owner"])
    try:
        async with MemoHubConnectorClient(
            ConnectorConnectionConfig(base_url="http://testserver"),
            transport=ASGITransport(app=app),
        ) as mh_client:
            cfg = FeishuSyncConfig(
                space_id="personal:owner",
                connector_name="feishu-eng",
                visibility=Visibility.PRIVATE,
                app_id_ref="env:TEST_FS_APP_ID",
                app_secret_ref="env:TEST_FS_APP_SECRET",
                folder_token="fldcnEngRoot",
                wiki_space_id="739001122",
                tags=("knowledge",),
            )
            async with FeishuSyncConnector(
                mh_client,
                cfg,
                upstream_transport=httpx.MockTransport(feishu_handler),
            ) as connector:
                # 1. Full sync: 1 Drive docx + 2 Wiki docs (root + child) = 3 ingested
                r1 = await connector.sync_once()
                assert isinstance(r1, FeishuSyncReport)
                assert r1.ingested == 3
                assert r1.updated == 0
                assert r1.skipped == 0
                assert r1.tombstoned == 0
                assert r1.errors == []
                assert r1.to_dict()["ingested"] == 3
                assert state["auth_calls"] == 1

                # Verify SQLite persistence contains ZERO plaintext secrets/tokens
                cred_ref, cfg_json = _read_connector_row_from_sqlite(
                    db_dir / "memohub.db", r1.connector_id
                )
                assert cred_ref == "env:TEST_FS_APP_SECRET"
                assert app_id not in cfg_json
                assert app_secret not in cfg_json
                assert tenant_token not in cfg_json
                parsed_cfg = json.loads(cfg_json)
                assert parsed_cfg["app_id_ref"] == "env:TEST_FS_APP_ID"
                assert parsed_cfg["app_secret_ref"] == "env:TEST_FS_APP_SECRET"
                assert parsed_cfg["wiki_space_id"] == "739001122"

                cursors = await mh_client.list_active_cursors(r1.connector_id)
                assert {c["external_id"] for c in cursors} == {
                    "feishu:doc:doxcnDrive01",
                    "feishu:wiki:wikcnRoot01",
                    "feishu:wiki:wikcnChild01",
                }

                for marker in (
                    "OLD_FS_DRIVE_ALPHA",
                    "FS_WIKI_ROOT_BETA",
                    "FS_WIKI_CHILD_GAMMA",
                ):
                    rec = await engine.recall(
                        ctx,
                        "personal:owner",
                        RecallRequest(query=marker, search_mode="hybrid"),
                    )
                    assert any(marker in c.text for c in rec.resource_chunks), marker

                # 2. Incremental rerun reuses cached in-memory token and skips all 3 docs
                r2 = await connector.sync_once()
                assert state["auth_calls"] == 1
                assert r2.ingested == 0
                assert r2.updated == 0
                assert r2.skipped == 3
                assert r2.tombstoned == 0
                assert r2.errors == []

                # 3. Edit Drive doc -> updated == 1, old version cleaned up, new recalled
                state["doc_contents"]["doxcnDrive01"] = (
                    "NEW_FS_DRIVE_DELTA: 所有 PR 需双人评审并通过门禁。",
                    "2",
                )
                r3 = await connector.sync_once()
                assert r3.ingested == 0
                assert r3.updated == 1
                assert r3.skipped == 2
                assert r3.tombstoned == 0
                assert r3.errors == []

                rec_old = await engine.recall(
                    ctx,
                    "personal:owner",
                    RecallRequest(query="OLD_FS_DRIVE_ALPHA", search_mode="hybrid"),
                )
                assert not any("OLD_FS_DRIVE_ALPHA" in c.text for c in rec_old.resource_chunks)
                rec_new = await engine.recall(
                    ctx,
                    "personal:owner",
                    RecallRequest(query="NEW_FS_DRIVE_DELTA", search_mode="hybrid"),
                )
                assert any("NEW_FS_DRIVE_DELTA" in c.text for c in rec_new.resource_chunks)

                # 4. Delete Drive doc + Wiki child node -> tombstoned == 2 -> zero recall
                state["drive_files"] = []
                state["wiki_child_nodes"]["wikcnRoot01"] = []
                r4 = await connector.sync_once()
                assert r4.ingested == 0
                assert r4.updated == 0
                assert r4.skipped == 1
                assert r4.tombstoned == 2
                assert r4.errors == []

                for del_marker in ("NEW_FS_DRIVE_DELTA", "FS_WIKI_CHILD_GAMMA"):
                    rec_del = await engine.recall(
                        ctx,
                        "personal:owner",
                        RecallRequest(query=del_marker, search_mode="hybrid"),
                    )
                    assert not any(
                        del_marker in c.text for c in rec_del.resource_chunks
                    ), del_marker

                rec_root = await engine.recall(
                    ctx,
                    "personal:owner",
                    RecallRequest(query="FS_WIKI_ROOT_BETA", search_mode="hybrid"),
                )
                assert any("FS_WIKI_ROOT_BETA" in c.text for c in rec_root.resource_chunks)
            # After exiting async with, in-memory tenant token is cleared
            assert connector._tenant_access_token is None
    finally:
        app.dependency_overrides.clear()
        await engine.stop()
        await engine.aclose()
        await storage.close()


# ── Credential Fail-Fast, Redaction & Validation Tests ───────────────────────


async def test_missing_or_invalid_credential_refs_fail_fast_with_zero_leakage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing/plaintext env refs fail fast with ConfigurationError and zero HTTP calls."""
    monkeypatch.delenv("MISSING_GH_TOKEN_VAR", raising=False)
    monkeypatch.delenv("MISSING_FS_ID_VAR", raising=False)
    monkeypatch.delenv("MISSING_FS_SECRET_VAR", raising=False)

    # 1. Plaintext / blank credential_ref rejected at config time without echoing raw secret
    raw_gh = "ghp_plaintext_secret_must_never_appear"
    with pytest.raises(ConfigurationError) as gh_exc:
        GitHubSyncConfig(
            owner="acme",
            repo_name="app",
            space_id="personal:owner",
            credential_ref=raw_gh,
        )
    assert raw_gh not in str(gh_exc.value)

    raw_fs = "feishu_raw_secret_must_never_appear"
    with pytest.raises(ConfigurationError) as fs_exc:
        FeishuSyncConfig(
            space_id="personal:owner",
            folder_token="fldcn123",
            app_secret_ref=raw_fs,
        )
    assert raw_fs not in str(fs_exc.value)

    with pytest.raises(ConfigurationError):
        GitHubSyncConfig(
            owner="acme",
            repo_name="app",
            space_id="personal:owner",
            credential_ref="",
        )

    # Feishu requires at least one of folder_token or wiki_space_id
    with pytest.raises(ValueError, match="folder_token or wiki_space_id"):
        FeishuSyncConfig(space_id="personal:owner")

    # 2. Missing env var fails fast BEFORE any upstream or MemoHub HTTP call
    calls: list[str] = []

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(500)

    transport = httpx.MockTransport(fail_if_called)
    async with MemoHubConnectorClient(
        ConnectorConnectionConfig(), transport=transport
    ) as mh_client:
        gh_cfg = GitHubSyncConfig(
            owner="acme",
            repo_name="app",
            space_id="personal:owner",
            credential_ref="env:MISSING_GH_TOKEN_VAR",
        )
        async with GitHubSyncConnector(
            mh_client, gh_cfg, upstream_transport=transport
        ) as gh_conn:
            with pytest.raises(ConfigurationError, match="MISSING_GH_TOKEN_VAR"):
                await gh_conn.sync_once()

        fs_cfg = FeishuSyncConfig(
            space_id="personal:owner",
            folder_token="fldcn123",
            app_id_ref="env:MISSING_FS_ID_VAR",
            app_secret_ref="env:MISSING_FS_SECRET_VAR",
        )
        async with FeishuSyncConnector(
            mh_client, fs_cfg, upstream_transport=transport
        ) as fs_conn:
            with pytest.raises(ConfigurationError, match="MISSING_FS_ID_VAR"):
                await fs_conn.sync_once()

    assert calls == []


async def test_error_messages_redact_resolved_tokens_and_feishu_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upstream auth/API errors must redact GitHub tokens, Feishu app_secret, and tenant token."""
    gh_secret = "ghp_error_redaction_secret_112233"
    fs_id = "cli_error_redaction_id_4455"
    fs_secret = "fs_error_redaction_secret_6677"
    fs_tenant = "t-g104_error_redaction_tenant_8899"
    monkeypatch.setenv("ERR_GH_TOKEN", gh_secret)
    monkeypatch.setenv("ERR_FS_ID", fs_id)
    monkeypatch.setenv("ERR_FS_SECRET", fs_secret)

    # 1. Feishu auth failure echoes app_secret -> ConnectorHttpError redacts it
    def feishu_auth_fail(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "code": 10003,
                "msg": f"invalid app_id={fs_id} app_secret={fs_secret} Bearer {fs_tenant}",
            },
        )

    def mh_noop(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "conn_1", "cursors": [], "total": 0})

    async with MemoHubConnectorClient(
        ConnectorConnectionConfig(), transport=httpx.MockTransport(mh_noop)
    ) as mh_client:
        fs_cfg = FeishuSyncConfig(
            space_id="personal:owner",
            folder_token="fldcn1",
            app_id_ref="env:ERR_FS_ID",
            app_secret_ref="env:ERR_FS_SECRET",
        )
        async with FeishuSyncConnector(
            mh_client, fs_cfg, upstream_transport=httpx.MockTransport(feishu_auth_fail)
        ) as fs_conn:
            with pytest.raises(ConnectorHttpError) as exc_info:
                await fs_conn.sync_once()
            msg = str(exc_info.value)
            assert fs_id not in msg
            assert fs_secret not in msg
            assert fs_tenant not in msg
            assert "[REDACTED]" in msg

        # 2. GitHub upstream 500 echoes token -> report.errors redacts it completely
        def gh_err(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                500,
                text=f"Upstream failure for Bearer {gh_secret} token {gh_secret}",
            )

        gh_cfg = GitHubSyncConfig(
            owner="acme",
            repo_name="app",
            space_id="personal:owner",
            credential_ref="env:ERR_GH_TOKEN",
            include_prs=False,
            include_docs=False,
        )
        async with GitHubSyncConnector(
            mh_client, gh_cfg, upstream_transport=httpx.MockTransport(gh_err)
        ) as gh_conn:
            report = await gh_conn.sync_once()
            assert len(report.errors) == 1
            assert gh_secret not in report.errors[0]
            assert "[REDACTED]" in report.errors[0]


# ── SSRF, Redirect Blocking & Bounded Response Tests ─────────────────────────


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://api.github.com",
        "https://user:pass@api.github.com",
        "https://token@open.feishu.cn",
        "http://localhost:8080",
        "http://sub.localhost:8080",
        "http://127.0.0.1:8080",
        "http://[::1]:8080",
        "http://10.0.0.1",
        "http://172.16.0.1",
        "http://192.168.1.10",
        "http://169.254.169.254",
        "http://[fe80::1]",
        "http://[fc00::1]",
        "http://[::ffff:127.0.0.1]",
        "http://0.0.0.0",
        "http://100.64.0.1",
        "http://metadata.google.internal",
        "http://internal-service.local",
        "http://127.1",
        "http://2130706433",
        "http://redis:6379",
    ],
)
async def test_ssrf_url_validation_rejects_disallowed_urls(bad_url: str) -> None:
    """Private, loopback, link-local, userinfo, and non-HTTP(S) URLs are rejected by default."""
    async with MemoHubConnectorClient(ConnectorConnectionConfig()) as mh_client:
        with pytest.raises((InvalidInputError, ValueError)):
            gh_cfg = GitHubSyncConfig(
                owner="acme",
                repo_name="app",
                space_id="personal:owner",
                api_base_url=bad_url,
                allow_private_base_url=False,
            )
            GitHubSyncConnector(mh_client, gh_cfg)

        with pytest.raises((InvalidInputError, ValueError)):
            fs_cfg = FeishuSyncConfig(
                space_id="personal:owner",
                folder_token="fldcn1",
                api_base_url=bad_url,
                allow_private_base_url=False,
            )
            FeishuSyncConnector(mh_client, fs_cfg)


async def test_ssrf_allow_private_opt_in_redirect_blocking_and_bounded_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opt-in private base URL succeeds; redirects and oversized responses are blocked."""
    monkeypatch.setenv("SEC_GH_TOKEN", "ghp_sec_test_123456")

    def mh_stub(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/connectors"):
            return httpx.Response(200, json={"id": "conn_sec_1"})
        return httpx.Response(200, json={"connector_id": "conn_sec_1", "cursors": [], "total": 0})

    async with MemoHubConnectorClient(
        ConnectorConnectionConfig(), transport=httpx.MockTransport(mh_stub)
    ) as mh_client:
        # 1. Explicit allow_private_base_url=True is accepted without custom transport
        priv_cfg = GitHubSyncConfig(
            owner="acme",
            repo_name="app",
            space_id="personal:owner",
            api_base_url="http://127.0.0.1:9999",
            allow_private_base_url=True,
        )
        priv_conn = GitHubSyncConnector(mh_client, priv_cfg)
        await priv_conn.aclose()

        # 2. Upstream 302 redirect is NOT followed and fails with status 302
        redirect_targets: list[str] = []

        def redirect_handler(request: httpx.Request) -> httpx.Response:
            redirect_targets.append(str(request.url))
            return httpx.Response(
                302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
            )

        redir_cfg = GitHubSyncConfig(
            owner="acme",
            repo_name="app",
            space_id="personal:owner",
            credential_ref="env:SEC_GH_TOKEN",
            include_prs=False,
            include_docs=False,
        )
        async with GitHubSyncConnector(
            mh_client, redir_cfg, upstream_transport=httpx.MockTransport(redirect_handler)
        ) as redir_conn:
            r_redir = await redir_conn.sync_once()
            assert len(redirect_targets) == 1
            assert len(r_redir.errors) == 1
            assert "redirect HTTP 302" in r_redir.errors[0]

        # 3. Oversized upstream response (> max_response_bytes) is aborted cleanly
        def huge_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"[" + (b" " * 4096) + b"]")

        async with GitHubSyncConnector(
            mh_client,
            redir_cfg,
            upstream_transport=httpx.MockTransport(huge_handler),
            max_response_bytes=512,
        ) as bounded_conn:
            r_huge = await bounded_conn.sync_once()
            assert len(r_huge.errors) == 1
            assert "exceeds maximum size" in r_huge.errors[0]


# ── Pagination Truncation Tombstone Safety Tests ─────────────────────────────


async def test_truncated_listings_never_tombstone_existing_cursors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When max_items truncates a listing or git tree is truncated, never tombstone cursors."""
    monkeypatch.setenv("TRUNC_GH_TOKEN", "ghp_trunc_token_123")
    tombstone_called: list[Any] = []

    def mh_handler(request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        if request.method == "POST" and path.endswith("/connectors"):
            return httpx.Response(200, json={"id": "conn_trunc"})
        if request.method == "GET" and path.endswith("/cursors"):
            return httpx.Response(
                200,
                json={
                    "connector_id": "conn_trunc",
                    "cursors": [
                        {
                            "external_id": "github:issue:1",
                            "content_sha256": "old",
                            "status": "active",
                        },
                        {
                            "external_id": "github:issue:999",
                            "content_sha256": "old",
                            "status": "active",
                        },
                        {
                            "external_id": "github:doc:docs/old.md",
                            "content_sha256": "old",
                            "status": "active",
                        },
                    ],
                    "total": 3,
                },
            )
        if request.method == "POST" and path.endswith("/retain"):
            return httpx.Response(
                202, json={"operation_id": "op_1", "source_id": "s1", "resource_id": "r1"}
            )
        if request.method == "PUT" and path.endswith("/cursors"):
            return httpx.Response(200, json={"id": "cur_1", "status": "active"})
        if request.method == "POST" and path.endswith(":tombstone"):
            tombstone_called.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"connector_id": "conn_trunc", "tombstoned_cursors": 1})
        return httpx.Response(404)

    def gh_handler(request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        if path.endswith("/issues"):
            return httpx.Response(
                200,
                json=[
                    {"number": 1, "title": "One", "state": "open", "body": "First"},
                    {"number": 2, "title": "Two", "state": "open", "body": "Second"},
                ],
            )
        if path.endswith("/git/trees/main"):
            return httpx.Response(200, json={"tree": [], "truncated": True})
        return httpx.Response(200, json=[])

    async with MemoHubConnectorClient(
        ConnectorConnectionConfig(), transport=httpx.MockTransport(mh_handler)
    ) as mh_client:
        # max_items=1 truncates the 2-issue list AND prevents docs from running
        cfg = GitHubSyncConfig(
            owner="acme",
            repo_name="app",
            space_id="personal:owner",
            credential_ref="env:TRUNC_GH_TOKEN",
            include_issues=True,
            include_prs=False,
            include_docs=True,
            max_items=1,
        )
        async with GitHubSyncConnector(
            mh_client, cfg, upstream_transport=httpx.MockTransport(gh_handler)
        ) as conn:
            report = await conn.sync_once()
            assert report.updated == 1
            assert report.tombstoned == 0
            assert report.errors == []
            assert tombstone_called == []

        # Even with large max_items, git tree truncated=True must NOT tombstone github:doc:*
        cfg_tree = GitHubSyncConfig(
            owner="acme",
            repo_name="app",
            space_id="personal:owner",
            credential_ref="env:TRUNC_GH_TOKEN",
            include_issues=False,
            include_prs=False,
            include_docs=True,
            max_items=50,
        )
        async with GitHubSyncConnector(
            mh_client, cfg_tree, upstream_transport=httpx.MockTransport(gh_handler)
        ) as conn2:
            report2 = await conn2.sync_once()
            assert report2.tombstoned == 0
            assert tombstone_called == []


async def test_pagination_binary_skip_and_feishu_truncation_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify multi-page pagination for GitHub/Feishu, binary doc skip, and Feishu truncation."""
    monkeypatch.setenv("PAGE_GH_TOKEN", "ghp_page_token_123")
    monkeypatch.setenv("PAGE_FS_ID", "cli_page_id")
    monkeypatch.setenv("PAGE_FS_SECRET", "fs_page_secret")

    retained_refs: list[str] = []
    tombstones: list[Any] = []

    def mh_handler(request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        if request.method == "POST" and path.endswith("/connectors"):
            return httpx.Response(200, json={"id": "conn_page"})
        if request.method == "GET" and path.endswith("/cursors"):
            return httpx.Response(
                200,
                json={
                    "connector_id": "conn_page",
                    "cursors": [
                        {
                            "external_id": "feishu:doc:doxcnExisting999",
                            "content_sha256": "abc",
                            "status": "active",
                        }
                    ],
                    "total": 1,
                },
            )
        if request.method == "POST" and path.endswith("/retain"):
            body = json.loads(request.content.decode("utf-8"))
            retained_refs.append(str(body.get("external_ref") or ""))
            return httpx.Response(
                202, json={"operation_id": "op_1", "source_id": "s1", "resource_id": "r1"}
            )
        if request.method == "PUT" and path.endswith("/cursors"):
            return httpx.Response(200, json={"id": "cur_1", "status": "active"})
        if request.method == "POST" and path.endswith(":tombstone"):
            tombstones.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"connector_id": "conn_page", "tombstoned_cursors": 1})
        return httpx.Response(404)

    # GitHub Enterprise base URL with /api/v3 prefix, 2 pages of issues, plus binary doc
    def ghe_handler(request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        qs = parse_qs(request.url.query.decode("utf-8"))
        if path == "/api/v3/repos/corp/svc/issues":
            page = int(qs.get("page", ["1"])[0])
            if page == 1:
                next_link = (
                    '<https://git.example.com/api/v3/repos/corp/svc/issues?page=2>; rel="next"'
                )
                return httpx.Response(
                    200,
                    headers={"Link": next_link},
                    json=[{"number": 1, "title": "Page 1 Issue", "state": "open", "body": "P1"}],
                )
            return httpx.Response(
                200,
                json=[{"number": 2, "title": "Page 2 Issue", "state": "open", "body": "P2"}],
            )
        if path == "/api/v3/repos/corp/svc/git/trees/main":
            return httpx.Response(
                200,
                json={
                    "tree": [
                        {"path": "docs/corrupt.txt", "type": "blob", "sha": "b1", "size": 10},
                        {"path": "docs/ok.md", "type": "blob", "sha": "b2", "size": 20},
                    ],
                    "truncated": False,
                },
            )
        if path == "/api/v3/repos/corp/svc/contents/docs/corrupt.txt":
            raw_bin = base64.b64encode(b"\xff\xfe\x00\x01binary").decode("ascii")
            return httpx.Response(200, json={"encoding": "base64", "content": raw_bin})
        if path == "/api/v3/repos/corp/svc/contents/docs/ok.md":
            return httpx.Response(200, json={"encoding": "base64", "content": _b64("# Valid Doc")})
        return httpx.Response(404)

    # Feishu 2-page Drive listing truncated by max_items=2 -> MUST NOT tombstone existing cursor
    def fs_handler(request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        qs = parse_qs(request.url.query.decode("utf-8"))
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(
                200,
                json={"code": 0, "tenant_access_token": "t-page-tok", "expire": 3600},
            )
        if path == "/open-apis/drive/v1/files":
            pt = qs.get("page_token", [None])[0]
            if pt is None:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "files": [
                                {"token": "doxcnP1", "name": "Doc 1", "type": "docx"},
                                {"token": "doxcnP2", "name": "Doc 2", "type": "docx"},
                            ],
                            "has_more": True,
                            "next_page_token": "page2tok",
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "files": [{"token": "doxcnP3", "name": "Doc 3", "type": "docx"}],
                        "has_more": False,
                    },
                },
            )
        if path.startswith("/open-apis/docx/v1/documents/"):
            return httpx.Response(200, json={"code": 0, "data": {"content": "Page content"}})
        return httpx.Response(404)

    async with MemoHubConnectorClient(
        ConnectorConnectionConfig(), transport=httpx.MockTransport(mh_handler)
    ) as mh_client:
        gh_cfg = GitHubSyncConfig(
            owner="corp",
            repo_name="svc",
            space_id="personal:owner",
            credential_ref="env:PAGE_GH_TOKEN",
            api_base_url="https://git.example.com/api/v3/",
            include_issues=True,
            include_prs=False,
            include_docs=True,
        )
        async with GitHubSyncConnector(
            mh_client, gh_cfg, upstream_transport=httpx.MockTransport(ghe_handler)
        ) as gh_conn:
            r_gh = await gh_conn.sync_once()
            assert r_gh.ingested == 3  # 2 paginated issues + 1 valid doc (corrupt.txt skipped)
            assert r_gh.errors == []
            assert "github:corp/svc:issue:1" in retained_refs
            assert "github:corp/svc:issue:2" in retained_refs
            assert "github:corp/svc:doc:docs/ok.md" in retained_refs

        fs_cfg = FeishuSyncConfig(
            space_id="personal:owner",
            folder_token="fldcnPaged",
            app_id_ref="env:PAGE_FS_ID",
            app_secret_ref="env:PAGE_FS_SECRET",
            max_items=2,
        )
        async with FeishuSyncConnector(
            mh_client, fs_cfg, upstream_transport=httpx.MockTransport(fs_handler)
        ) as fs_conn:
            r_fs = await fs_conn.sync_once()
            assert r_fs.ingested == 2
            assert r_fs.tombstoned == 0
            assert r_fs.errors == []
            assert tombstones == []


def test_cli_sync_subcommand_validation_and_secret_safety(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`memohub sync` validates provider args, enforces env:<VAR>, and never echoes secrets."""
    from memohub.cli import build_parser, main

    parser = build_parser()
    parsed = parser.parse_args(
        [
            "sync",
            "--provider",
            "github",
            "--owner",
            "acme",
            "--repo",
            "memohub",
            "--space",
            "team:eng",
            "--visibility",
            "team",
            "--token-env",
            "env:MY_GH_TOKEN",
            "--no-include-prs",
            "--json",
        ]
    )
    assert parsed.command == "sync"
    assert parsed.provider == "github"
    assert parsed.owner == "acme"
    assert parsed.repo_name == "memohub"
    assert parsed.include_prs is False
    assert parsed.as_json is True

    # Missing --owner / --repo returns exit 2
    rc_missing = main(["sync", "--provider", "github", "--space", "personal:owner"])
    assert rc_missing == 2
    assert "--owner" in capsys.readouterr().err

    # Plaintext token in --token-env is rejected with exit 2 and NEVER echoed
    raw_secret = "ghp_cliPlaintextSecretShouldNeverEcho999"
    rc_plain = main(
        [
            "sync",
            "--provider",
            "github",
            "--owner",
            "acme",
            "--repo",
            "memohub",
            "--token-env",
            raw_secret,
        ]
    )
    assert rc_plain == 2
    err_plain = capsys.readouterr().err
    assert raw_secret not in err_plain
    assert "env:<ENV_VAR_NAME>" in err_plain

    # Missing env var fails fast with exit 2
    monkeypatch.delenv("MISSING_CLI_GH_TOKEN", raising=False)
    rc_env = main(
        [
            "sync",
            "--provider",
            "github",
            "--owner",
            "acme",
            "--repo",
            "memohub",
            "--token-env",
            "env:MISSING_CLI_GH_TOKEN",
        ]
    )
    assert rc_env == 2
    assert "MISSING_CLI_GH_TOKEN" in capsys.readouterr().err

    # Feishu without --folder-token or --wiki-space-id returns exit 2
    rc_fs = main(["sync", "--provider", "feishu", "--space", "personal:owner"])
    assert rc_fs == 2
    assert "folder_token" in capsys.readouterr().err

    # --max-items <= 0 returns exit 2
    rc_max = main(
        [
            "sync",
            "--provider",
            "github",
            "--owner",
            "acme",
            "--repo",
            "memohub",
            "--max-items",
            "0",
        ]
    )
    assert rc_max == 2
    assert "max-items" in capsys.readouterr().err

    # Invalid port in api_base_url rejected
    with pytest.raises(InvalidInputError, match="port"):
        GitHubSyncConfig(
            owner="acme",
            repo_name="memohub",
            space_id="personal:owner",
            api_base_url="https://api.github.com:99999",
        )


@pytest.mark.asyncio
async def test_feishu_incomplete_pagination_never_tombstones_and_refreshes_expired_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Feishu has_more=True without next_token must NOT tombstone; 401/99991663 refreshes token."""
    monkeypatch.setenv("AUDIT_FS_ID", "cli_audit_id")
    monkeypatch.setenv("AUDIT_FS_SECRET", "sec_audit_secret")

    auth_calls = 0
    drive_calls = 0
    tombstones: list[list[str]] = []

    def fs_handler(request: httpx.Request) -> httpx.Response:
        nonlocal auth_calls, drive_calls
        path = request.url.path
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            auth_calls += 1
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "tenant_access_token": f"t-token-{auth_calls}",
                    "expire": 7200,
                },
            )
        auth_hdr = request.headers.get("Authorization", "")
        if path == "/open-apis/drive/v1/files":
            drive_calls += 1
            # First call returns Feishu token-expired code 99991663
            if drive_calls == 1:
                return httpx.Response(200, json={"code": 99991663, "msg": "token expired"})
            # Second call (with refreshed t-token-2) returns HTTP 401 -> next sync tests 401 path
            if auth_hdr == "Bearer t-token-2":
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "files": [{"token": "doxcnLive1", "name": "Live 1", "type": "docx"}],
                            "has_more": True,
                            "next_page_token": "",
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "files": [{"token": "doxcnLive1", "name": "Live 1", "type": "docx"}],
                        "has_more": False,
                    },
                },
            )
        if path == "/open-apis/docx/v1/documents/doxcnLive1/raw_content":
            if auth_hdr == "Bearer t-token-2":
                # Trigger HTTP 401 refresh path mid-sync!
                return httpx.Response(401, json={"code": 99991661, "msg": "unauthorized"})
            assert auth_hdr == "Bearer t-token-3"
            return httpx.Response(200, json={"code": 0, "data": {"content": "Refreshed body"}})
        return httpx.Response(404)

    def mh_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/connectors"):
            return httpx.Response(200, json={"id": "conn_fs_audit"})
        if request.method == "GET" and path.endswith("/cursors"):
            return httpx.Response(
                200,
                json={
                    "cursors": [
                        {
                            "external_id": "feishu:doc:doxcnPage2",
                            "status": "active",
                            "content_sha256": "a" * 64,
                        }
                    ]
                },
            )
        if request.method == "POST" and path.endswith("/retain"):
            return httpx.Response(200, json={"resource_id": "res_1", "source_id": "res_1"})
        if request.method == "PUT" and path.endswith("/cursors"):
            return httpx.Response(200, json={"id": "cur_1"})
        if request.method == "POST" and path.endswith(":tombstone"):
            tombstones.append(json.loads(request.content)["external_ids"])
            return httpx.Response(200, json={"tombstoned_cursors": 1})
        return httpx.Response(404)

    async with MemoHubConnectorClient(
        ConnectorConnectionConfig(), transport=httpx.MockTransport(mh_handler)
    ) as mh_client:
        fs_cfg = FeishuSyncConfig(
            space_id="personal:owner",
            folder_token="fldcnAudit",
            app_id_ref="env:AUDIT_FS_ID",
            app_secret_ref="env:AUDIT_FS_SECRET",
        )
        async with FeishuSyncConnector(
            mh_client, fs_cfg, upstream_transport=httpx.MockTransport(fs_handler)
        ) as fs_conn:
            report = await fs_conn.sync_once()
            assert auth_calls == 3  # initial + 99991663 refresh + 401 refresh
            assert report.ingested == 1
            assert report.tombstoned == 0
            assert report.errors == []
            assert tombstones == []  # has_more=True + empty next_page_token must NOT tombstone!



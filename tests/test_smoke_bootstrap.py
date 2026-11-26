"""Bootstrap smoke tests for runtime deps, exceptions, settings, and domain models."""

from datetime import UTC, datetime

import sqlite_vec

from memohub.config import Settings
from memohub.exceptions import (
    ConfigurationError,
    EmbeddingDimensionError,
    MemoHubError,
    WriteBlockedError,
)
from memohub.models import (
    AclEntry,
    AclPermission,
    ExtractedFact,
    ExtractionResult,
    ExtractStatus,
    MemoryItem,
    MemoryRevision,
    MemorySource,
    RetainResponse,
    SpaceKind,
    SpaceRecord,
    Visibility,
)


def test_sqlite_vec_loadable_in_memory() -> None:
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    version = conn.execute("SELECT vec_version()").fetchone()[0]
    conn.close()
    assert version.startswith("v")


def test_exceptions_and_settings_defaults() -> None:
    err = WriteBlockedError("prompt injection blocked", matched_rules=["pi_ignore_instructions"])
    assert isinstance(err, MemoHubError)
    assert err.matched_rules == ["pi_ignore_instructions"]
    assert issubclass(ConfigurationError, MemoHubError)
    assert issubclass(EmbeddingDimensionError, MemoHubError)

    cfg = Settings(_env_file=None)
    assert cfg.block_prompt_injection is True
    assert cfg.buffer_flush_interval_s == 30.0
    assert cfg.prompt_version == "v1"


def test_extended_domain_models() -> None:
    now = datetime.now(UTC)
    space = SpaceRecord(id="team:alpha", tenant_id="t1", kind=SpaceKind.TEAM, owner_id="u1")
    acl = AclEntry(
        id="acl_1",
        tenant_id="t1",
        space_id="team:alpha",
        resource_uri_prefix="mem://team/alpha/incidents/",
        principal_id="u2",
        role="member",
        permission=AclPermission.READ,
    )
    src = MemorySource(
        id="src_1",
        tenant_id="t1",
        space_id="team:alpha",
        subject_id="u1",
        content="你好世界",
        content_hash="abc",
        operation_id="op_1",
        occurred_at=now,
    )
    item = MemoryItem(
        id="mem_1",
        tenant_id="t1",
        space_id="team:alpha",
        user_id="u1",
        uri_path="mem://team/alpha/conventions/1.md",
        text="统一使用 uv 管理依赖",
        content_hash="def",
        fts_tokens="统一 使用 uv 管理 依赖",
    )
    rev = MemoryRevision(
        id="rev_1",
        tenant_id="t1",
        memory_id="mem_1",
        action="created",
        actor_id="system",
    )
    extracted = ExtractionResult(
        add=[ExtractedFact(text="用户住在上海", supersedes_indices=[1])],
        invalidate_indices=[1],
        profile_static=["常驻上海"],
        profile_dynamic=["本周冲刺 Week 1"],
    )
    resp = RetainResponse(
        operation_id="op_1",
        source_id="src_1",
        deduplicated=True,
        matched_rules=["cn_mobile"],
    )

    assert space.default_visibility == Visibility.PRIVATE
    assert acl.permission == AclPermission.READ
    assert src.extract_status == ExtractStatus.PENDING
    assert item.prompt_version == "v1"
    assert rev.action == "created"
    assert extracted.add[0].supersedes_indices == [1]
    assert resp.deduplicated is True

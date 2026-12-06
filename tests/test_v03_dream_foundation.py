"""v0.3-M2 Stage 1 tests: Dream models, settings, helpers, and StorageRepository contract."""

from __future__ import annotations

import inspect
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from memohub.config import Settings
from memohub.models import (
    ConsolidatedObservation,
    ConsolidationResult,
    DreamBucketSummary,
    DreamRequest,
    DreamResponse,
    FactType,
    MemoryItem,
    MemoryLayer,
    RecallFilters,
    Visibility,
)
from memohub.storage.base import (
    StorageRepository,
    build_observation_uri,
    build_recall_filter_sql,
    compute_bucket_fingerprint,
    compute_decay_weight,
    recall_filters_are_empty,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_ENV_EXAMPLE_PATH = _REPO_ROOT / ".env.example"
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_LONG_SK_SECRET_RE = re.compile(r"sk-[A-Za-z0-9]{20,}")
_WINDOWS_DRIVE_PATH_RE = re.compile(r"(?i)[a-z]:\\")
_NON_LOOPBACK_IPV4_RE = re.compile(
    r"\b(?!127\.0\.0\.1\b)(?!0\.0\.0\.0\b)(?:\d{1,3}\.){3}\d{1,3}\b"
)


def _make_memory_item(
    item_id: str,
    *,
    version: int = 1,
    content_hash: str | None = None,
    attrs: dict[str, object] | None = None,
    visibility: Visibility = Visibility.PRIVATE,
    layer: MemoryLayer = MemoryLayer.L1_FACT,
) -> MemoryItem:
    return MemoryItem(
        id=item_id,
        tenant_id="t1",
        space_id="personal:alice",
        user_id="alice",
        agent_id="claude",
        visibility=visibility,
        uri_path=f"mem://personal/alice/memories/world/{item_id}.md",
        layer=layer,
        fact_type=FactType.WORLD,
        text=f"Fact {item_id}",
        content_hash=content_hash if content_hash is not None else f"hash-{item_id}",
        attrs=dict(attrs) if attrs is not None else {},
        version=version,
    )


def test_recall_filters_layers_and_sql_helpers() -> None:
    """RecallFilters.layers defaults to None and integrates with empty-check and SQL builder."""
    default_filters = RecallFilters()
    assert default_filters.layers is None
    assert recall_filters_are_empty(None) is False
    assert recall_filters_are_empty(default_filters) is False
    assert build_recall_filter_sql(default_filters, pg=False) == ([], [])
    assert build_recall_filter_sql(default_filters, pg=True) == ([], [])

    empty_layers = RecallFilters(layers=[])
    assert recall_filters_are_empty(empty_layers) is True
    assert build_recall_filter_sql(empty_layers, pg=False) == (["1 = 0"], [])
    assert build_recall_filter_sql(empty_layers, pg=True) == (["1 = 0"], [])

    # Existing empty checks remain intact
    assert recall_filters_are_empty(RecallFilters(fact_types=[])) is True
    assert recall_filters_are_empty(RecallFilters(visibilities=[])) is True

    obs_only = RecallFilters(layers=[MemoryLayer.L2_OBSERVATION, MemoryLayer.L2_OBSERVATION])
    assert recall_filters_are_empty(obs_only) is False
    assert build_recall_filter_sql(obs_only, pg=False) == (
        ["m.layer IN (?)"],
        ["L2_observation"],
    )
    assert build_recall_filter_sql(obs_only, pg=True) == (
        ["m.layer = ANY(%s)"],
        [["L2_observation"]],
    )

    both_layers = RecallFilters(layers=[MemoryLayer.L1_FACT, MemoryLayer.L2_OBSERVATION])
    assert build_recall_filter_sql(both_layers, pg=False) == (
        ["m.layer IN (?,?)"],
        ["L1_fact", "L2_observation"],
    )
    assert build_recall_filter_sql(both_layers, pg=True) == (
        ["m.layer = ANY(%s)"],
        [["L1_fact", "L2_observation"]],
    )

    with pytest.raises(ValidationError):
        RecallFilters(layers=["L9_invalid"])  # type: ignore[list-item]


def test_dream_and_consolidation_models_validation_and_defaults() -> None:
    """Validate Dream/Consolidation Pydantic models, defaults, and bounds."""
    obs_a = ConsolidatedObservation(text="Alice prefers dark mode across editors.")
    obs_b = ConsolidatedObservation(
        text="Team uses PostgreSQL with pgvector.",
        summary_l0="PostgreSQL + pgvector stack",
        parent_indices=[1, 2, 3],
        confidence=1.0,
    )
    assert obs_a.summary_l0 == ""
    assert obs_a.parent_indices == []
    assert obs_a.confidence == 0.85
    assert obs_a.parent_indices is not obs_b.parent_indices
    assert ConsolidatedObservation(text="low", confidence=0.0).confidence == 0.0

    for bad_conf in (-0.01, 1.01):
        with pytest.raises(ValidationError):
            ConsolidatedObservation(text="invalid", confidence=bad_conf)

    empty_res = ConsolidationResult()
    assert empty_res.observations == []
    filled_res = ConsolidationResult(observations=[obs_a, obs_b])
    assert len(filled_res.observations) == 2

    default_req = DreamRequest()
    assert default_req.min_facts is None
    assert default_req.dry_run is False
    assert default_req.visibility is None

    assert DreamRequest(min_facts=2, dry_run=True, visibility=Visibility.TEAM).min_facts == 2
    assert DreamRequest(min_facts=50).min_facts == 50

    for bad_min_facts in (-1, 0, 1, 51, 100):
        with pytest.raises(ValidationError):
            DreamRequest(min_facts=bad_min_facts)

    all_statuses = (
        "consolidated",
        "skipped_idempotent",
        "skipped_below_threshold",
        "dry_run",
        "aborted_conflict",
        "aborted_erasure",
        "no_output",
    )
    summaries = [
        DreamBucketSummary(visibility=Visibility.PRIVATE, owner_scope="user:alice", status=st)
        for st in all_statuses
    ]
    assert [s.status for s in summaries] == list(all_statuses)
    assert summaries[0].active_l1_count == 0
    assert summaries[0].deduped_count == 0
    assert summaries[0].decay_updated_count == 0
    assert summaries[0].observation_id is None

    with pytest.raises(ValidationError):
        DreamBucketSummary(
            visibility=Visibility.TEAM,
            owner_scope="team",
            status="unknown_status",  # type: ignore[arg-type]
        )

    resp = DreamResponse(space_id="team:eng")
    assert resp.space_id == "team:eng"
    assert resp.dry_run is False
    assert resp.buckets_scanned == 0
    assert resp.deduped_facts == 0
    assert resp.decay_updated == 0
    assert resp.observations_created == 0
    assert resp.skipped_buckets == 0
    assert resp.aborted_buckets == 0
    assert resp.buckets == []
    assert resp.latency_ms == 0.0

    full_resp = DreamResponse(
        space_id="team:eng",
        dry_run=False,
        buckets_scanned=1,
        deduped_facts=2,
        decay_updated=4,
        observations_created=1,
        skipped_buckets=0,
        aborted_buckets=0,
        buckets=[
            DreamBucketSummary(
                visibility=Visibility.TEAM,
                owner_scope="team",
                active_l1_count=4,
                deduped_count=2,
                decay_updated_count=4,
                observation_id="obs-123",
                status="consolidated",
            )
        ],
        latency_ms=12.5,
    )
    round_tripped = DreamResponse.model_validate_json(full_resp.model_dump_json())
    assert round_tripped == full_resp


def test_dream_settings_defaults_env_overrides_and_env_example(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify MEMOHUB_DREAM_* defaults, env overrides, bounds, and clean .env.example docs."""
    for env_key in (
        "MEMOHUB_DREAM_INTERVAL_S",
        "MEMOHUB_DREAM_MIN_FACTS",
        "MEMOHUB_DREAM_DECAY_HALF_LIFE_DAYS",
    ):
        monkeypatch.delenv(env_key, raising=False)

    cfg = Settings(_env_file=None)
    assert cfg.dream_interval_s == 0.0
    assert cfg.dream_min_facts == 3
    assert cfg.dream_decay_half_life_days == 30.0

    monkeypatch.setenv("MEMOHUB_DREAM_INTERVAL_S", "3600")
    monkeypatch.setenv("MEMOHUB_DREAM_MIN_FACTS", "5")
    monkeypatch.setenv("MEMOHUB_DREAM_DECAY_HALF_LIFE_DAYS", "14.5")
    overridden = Settings(_env_file=None)
    assert overridden.dream_interval_s == 3600.0
    assert overridden.dream_min_facts == 5
    assert overridden.dream_decay_half_life_days == 14.5

    monkeypatch.setenv("MEMOHUB_DREAM_INTERVAL_S", "-0.1")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
    monkeypatch.setenv("MEMOHUB_DREAM_INTERVAL_S", "0")

    monkeypatch.setenv("MEMOHUB_DREAM_MIN_FACTS", "1")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
    monkeypatch.setenv("MEMOHUB_DREAM_MIN_FACTS", "2")
    assert Settings(_env_file=None).dream_min_facts == 2

    for bad_hl in ("0", "-10"):
        monkeypatch.setenv("MEMOHUB_DREAM_DECAY_HALF_LIFE_DAYS", bad_hl)
        with pytest.raises(ValidationError):
            Settings(_env_file=None)

    env_text = _ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
    for key in (
        "MEMOHUB_DREAM_INTERVAL_S=",
        "MEMOHUB_DREAM_MIN_FACTS=",
        "MEMOHUB_DREAM_DECAY_HALF_LIFE_DAYS=",
    ):
        assert key in env_text, f"Missing {key} in .env.example"
    assert not _LONG_SK_SECRET_RE.search(env_text)
    assert not _WINDOWS_DRIVE_PATH_RE.search(env_text)
    assert not _NON_LOOPBACK_IPV4_RE.search(env_text)


def test_compute_bucket_fingerprint_determinism_sensitivity_and_decay_insensitivity() -> None:
    """Bucket fingerprint is order-independent, version/hash/membership-sensitive, decay-stable."""
    item_a = _make_memory_item("m-a", version=1, content_hash="ha", attrs={"decay_weight": 1.0})
    item_b = _make_memory_item("m-b", version=2, content_hash="hb", attrs={"decay_weight": 0.9})
    item_c = _make_memory_item("m-c", version=1, content_hash="hc", attrs={"decay_weight": 0.8})

    fp_empty = compute_bucket_fingerprint([])
    assert _SHA256_HEX_RE.fullmatch(fp_empty)

    fp_ab = compute_bucket_fingerprint([item_a, item_b])
    fp_ba = compute_bucket_fingerprint([item_b, item_a])
    assert _SHA256_HEX_RE.fullmatch(fp_ab)
    assert fp_ab == fp_ba
    assert fp_ab != fp_empty

    # decay_weight-only refresh preserves fingerprint
    item_a_decayed = item_a.model_copy(update={"attrs": {"decay_weight": 0.42, "extra": "x"}})
    item_b_decayed = item_b.model_copy(update={"attrs": {"decay_weight": 0.25}})
    assert compute_bucket_fingerprint([item_a_decayed, item_b_decayed]) == fp_ab

    # Adding an item changes fingerprint
    assert compute_bucket_fingerprint([item_a, item_b, item_c]) != fp_ab

    # Removing an item changes fingerprint
    assert compute_bucket_fingerprint([item_a]) != fp_ab

    # Bumping version changes fingerprint
    item_a_v2 = item_a.model_copy(update={"version": 2})
    assert compute_bucket_fingerprint([item_a_v2, item_b]) != fp_ab

    # Changing content_hash changes fingerprint
    item_a_newhash = item_a.model_copy(update={"content_hash": "ha-new"})
    assert compute_bucket_fingerprint([item_a_newhash, item_b]) != fp_ab


def test_compute_decay_weight_curve_clamping_and_timezone_safety() -> None:
    """Deterministic exponential decay clamps to [floor, 1.0] and treats naive datetimes as UTC."""
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)

    # 0 days -> 1.0
    assert compute_decay_weight(now, now=now) == 1.0

    # Half-life (30 days) -> 0.5
    assert compute_decay_weight(now - timedelta(days=30), now=now) == 0.5

    # Custom half-life (10 days) -> 0.5
    assert compute_decay_weight(now - timedelta(days=10), now=now, half_life_days=10.0) == 0.5

    # Intermediate (15 days on 30-day half-life) -> round(sqrt(0.5), 4) == 0.7071
    assert compute_decay_weight(now - timedelta(days=15), now=now) == 0.7071

    # 2x half-life (60 days) -> 0.25
    assert compute_decay_weight(now - timedelta(days=60), now=now) == 0.25

    # Very old (365 days & 10_000 days) -> clamped to floor 0.25 (or custom floor)
    assert compute_decay_weight(now - timedelta(days=365), now=now) == 0.25
    assert compute_decay_weight(now - timedelta(days=10_000), now=now) == 0.25
    assert compute_decay_weight(now - timedelta(days=365), now=now, floor=0.1) == 0.1

    # Future timestamp -> clamped to 1.0
    assert compute_decay_weight(now + timedelta(days=7), now=now) == 1.0

    # Naive datetimes treated safely as UTC
    naive_now = datetime(2026, 6, 1, 12, 0, 0)
    naive_30d = datetime(2026, 5, 2, 12, 0, 0)
    assert compute_decay_weight(naive_30d, now=now) == 0.5
    assert compute_decay_weight(now - timedelta(days=30), now=naive_now) == 0.5
    assert compute_decay_weight(naive_30d, now=naive_now) == 0.5

    # Non-UTC aware offset converted cleanly to UTC
    tz_plus8 = timezone(timedelta(hours=8))
    same_instant_plus8 = now.astimezone(tz_plus8)
    assert compute_decay_weight(same_instant_plus8, now=now) == 1.0

    # Default now=None works without error
    assert compute_decay_weight(datetime.now(UTC) + timedelta(seconds=60)) == 1.0

    # Invalid parameters rejected
    with pytest.raises(ValueError):
        compute_decay_weight(now, now=now, half_life_days=0.0)
    with pytest.raises(ValueError):
        compute_decay_weight(now, now=now, half_life_days=-5.0)
    with pytest.raises(ValueError):
        compute_decay_weight(now, now=now, floor=-0.1)
    with pytest.raises(ValueError):
        compute_decay_weight(now, now=now, floor=1.1)


@pytest.mark.parametrize(
    ("space_id", "visibility", "user_id", "agent_id", "uri_path", "obs_id", "expected"),
    [
        # Personal spaces
        (
            "personal:alice",
            Visibility.PRIVATE,
            "alice",
            "claude",
            "mem://personal/alice/memories/world/1.md",
            "obs-1",
            "mem://personal/alice/observations/obs-1.md",
        ),
        (
            "personal",
            Visibility.PRIVATE,
            "alice",
            "claude",
            "mem://personal/alice/memories/world/1.md",
            "obs-1b",
            "mem://personal/alice/observations/obs-1b.md",
        ),
        # Team spaces (no double team/team prefix)
        (
            "team:eng",
            Visibility.TEAM,
            "alice",
            "claude",
            "mem://team/eng/experiences/1.md",
            "obs-2",
            "mem://team/eng/observations/obs-2.md",
        ),
        (
            "team",
            Visibility.TEAM,
            "alice",
            "claude",
            "mem://team/experiences/1.md",
            "obs-2b",
            "mem://team/observations/obs-2b.md",
        ),
        # Custom space IDs
        (
            "proj-alpha",
            Visibility.TEAM,
            "alice",
            "claude",
            "mem://team/proj-alpha/world/1.md",
            "obs-3",
            "mem://team/proj-alpha/observations/obs-3.md",
        ),
        (
            "project:apollo",
            Visibility.TEAM,
            "alice",
            "claude",
            "mem://team/project/apollo/world/1.md",
            "obs-3b",
            "mem://team/project/apollo/observations/obs-3b.md",
        ),
        # Restricted buckets (leaf file, dir with trailing slash, and root mem://)
        (
            "team:eng",
            Visibility.RESTRICTED,
            "alice",
            "claude",
            "mem://team/eng/security/secret1.md",
            "obs-4",
            "mem://team/eng/security/observations/obs-4.md",
        ),
        (
            "team:eng",
            Visibility.RESTRICTED,
            "alice",
            "claude",
            "mem://team/eng/security/",
            "obs-4b",
            "mem://team/eng/security/observations/obs-4b.md",
        ),
        (
            "team:eng",
            Visibility.RESTRICTED,
            "alice",
            "claude",
            "mem://",
            "obs-4c",
            "mem://observations/obs-4c.md",
        ),
        (
            "team:eng",
            Visibility.RESTRICTED,
            "alice",
            "claude",
            "",
            "obs-4d",
            "mem://observations/obs-4d.md",
        ),
        # Agent bucket in team space
        (
            "team:eng",
            Visibility.AGENT,
            "alice",
            "coder-bot",
            "mem://agent/coder-bot/experiences/1.md",
            "obs-5",
            "mem://agent/coder-bot/observations/obs-5.md",
        ),
        # Private bucket in team space
        (
            "team:eng",
            Visibility.PRIVATE,
            "alice",
            "claude",
            "mem://private/alice/notes/1.md",
            "obs-6",
            "mem://private/alice/observations/obs-6.md",
        ),
    ],
)
def test_build_observation_uri_all_buckets(
    space_id: str,
    visibility: Visibility,
    user_id: str,
    agent_id: str,
    uri_path: str,
    obs_id: str,
    expected: str,
) -> None:
    """build_observation_uri formats canonical mem:// observation paths for all 5 bucket types."""
    actual = build_observation_uri(
        space_id,
        visibility,
        user_id=user_id,
        agent_id=agent_id,
        uri_path=uri_path,
        obs_id=obs_id,
    )
    assert actual == expected
    assert "mem:///" not in actual
    assert "//observations/" not in actual.removeprefix("mem://")


def test_storage_repository_dream_abstract_contract_has_44_methods() -> None:
    """StorageRepository exposes all 4 new async Dream methods (73 abstract methods incl. v1.1)."""
    abstracts = StorageRepository.__abstractmethods__
    dream_methods = (
        "list_active_l1_for_dream",
        "update_memory_decay_weights",
        "commit_dream_observation",
        "list_active_spaces_for_dream",
    )
    for method_name in dream_methods:
        assert method_name in abstracts, f"Missing abstract method: {method_name}"
        method = getattr(StorageRepository, method_name)
        assert inspect.iscoroutinefunction(method), f"{method_name} must be async def"

    assert len(abstracts) == 102

    # Verify exact signatures and defaults
    sig_list_l1 = inspect.signature(StorageRepository.list_active_l1_for_dream)
    assert list(sig_list_l1.parameters) == ["self", "ctx", "space_id", "visibility", "limit"]
    assert sig_list_l1.parameters["visibility"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig_list_l1.parameters["visibility"].default is None
    assert sig_list_l1.parameters["limit"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig_list_l1.parameters["limit"].default == 500

    sig_decay = inspect.signature(StorageRepository.update_memory_decay_weights)
    assert list(sig_decay.parameters) == ["self", "ctx", "space_id", "weights"]

    sig_commit = inspect.signature(StorageRepository.commit_dream_observation)
    assert list(sig_commit.parameters) == [
        "self",
        "ctx",
        "observation",
        "embedding",
        "bucket_scope",
        "expected_parent_versions",
        "parent_source_pairs",
        "supersede_existing_in_bucket",
    ]
    for kw_param in (
        "bucket_scope",
        "expected_parent_versions",
        "parent_source_pairs",
        "supersede_existing_in_bucket",
    ):
        assert sig_commit.parameters[kw_param].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig_commit.parameters["supersede_existing_in_bucket"].default is True

    sig_spaces = inspect.signature(StorageRepository.list_active_spaces_for_dream)
    assert list(sig_spaces.parameters) == ["self", "ctx", "limit"]
    assert sig_spaces.parameters["limit"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig_spaces.parameters["limit"].default == 100

    with pytest.raises(TypeError):
        StorageRepository()  # type: ignore[abstract]

"""TDD tests for quota/cost engine, Prometheus metrics, and upstream usage capture (v1.0-M3)."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from memohub.config import Settings
from memohub.core.llm_router import ModelRouter
from memohub.core.metrics import PROMETHEUS_CONTENT_TYPE, MetricsRegistry
from memohub.core.quota_cost import (
    DEFAULT_MODEL_PRICING,
    CapturedModelUsage,
    ModelPricing,
    ModelPricingTable,
    capture_model_usage,
    emit_captured_usage,
    estimate_tokens,
    seconds_until_next_utc_month,
    utc_month_start,
)
from memohub.core.rerank_client import RerankClient
from memohub.exceptions import ConfigurationError

_REQUIRED_BUILTIN_MODELS = (
    "deepseek-chat",
    "deepseek-reasoner",
    "qwen-turbo",
    "qwen-plus",
    "qwen-max",
    "gpt-4o-mini",
    "gpt-4o",
    "BAAI/bge-m3",
    "text-embedding-3-small",
    "text-embedding-3-large",
    "BAAI/bge-reranker-v2-m3",
    "_default",
)


def test_capture_model_usage_nesting_exception_safety_and_validation() -> None:
    """capture_model_usage is nest-safe, restores context on error, and rejects bools."""
    # No-op outside active capture context (never raises)
    emit_captured_usage(prompt_tokens=10, completion_tokens=5, model="deepseek-chat")

    with capture_model_usage() as outer:
        emit_captured_usage(prompt_tokens=100, completion_tokens=50, model="deepseek-chat")
        # Bool fields MUST be rejected without polluting bucket
        emit_captured_usage(prompt_tokens=True, completion_tokens=10, model="deepseek-chat")  # type: ignore[arg-type]
        emit_captured_usage(prompt_tokens=10, completion_tokens=False, model="deepseek-chat")  # type: ignore[arg-type]
        emit_captured_usage(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=True,  # type: ignore[arg-type]
            model="deepseek-chat",
        )
        # Negative values clamp to 0
        emit_captured_usage(prompt_tokens=-20, completion_tokens=-5, model="qwen-turbo")

        with capture_model_usage() as inner:
            emit_captured_usage(
                prompt_tokens=30,
                completion_tokens=10,
                total_tokens=48,
                model="deepseek-reasoner",
                estimated=True,
            )
            assert inner == [
                CapturedModelUsage(
                    prompt_tokens=30,
                    completion_tokens=10,
                    total_tokens=48,
                    model="deepseek-reasoner",
                    estimated=True,
                )
            ]

        # Exception inside nested context still restores outer context cleanly
        with pytest.raises(RuntimeError, match="inner-boom"):
            with capture_model_usage() as failed_inner:
                emit_captured_usage(prompt_tokens=7, model="BAAI/bge-m3")
                assert len(failed_inner) == 1
                raise RuntimeError("inner-boom")

        emit_captured_usage(prompt_tokens=12, model="BAAI/bge-m3")

    assert outer == [
        CapturedModelUsage(
            prompt_tokens=100,
            completion_tokens=50,
            total_tokens=150,
            model="deepseek-chat",
            estimated=False,
        ),
        CapturedModelUsage(
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            model="qwen-turbo",
            estimated=False,
        ),
        CapturedModelUsage(
            prompt_tokens=12,
            completion_tokens=0,
            total_tokens=12,
            model="BAAI/bge-m3",
            estimated=False,
        ),
    ]

    # After exiting outermost context, emits become no-op again
    emit_captured_usage(prompt_tokens=999, model="deepseek-chat")
    assert len(outer) == 3


@pytest.mark.asyncio
async def test_capture_model_usage_isolates_concurrent_asyncio_tasks() -> None:
    """ContextVar isolates concurrent asyncio tasks without cross-talk."""

    async def _worker(model_name: str, tokens: int) -> list[CapturedModelUsage]:
        with capture_model_usage() as captured:
            await asyncio.sleep(0.01)
            emit_captured_usage(prompt_tokens=tokens, completion_tokens=1, model=model_name)
            await asyncio.sleep(0.01)
            return list(captured)

    res_a, res_b = await asyncio.gather(
        _worker("deepseek-chat", 111),
        _worker("qwen-plus", 222),
    )
    assert len(res_a) == 1 and res_a[0].model == "deepseek-chat" and res_a[0].prompt_tokens == 111
    assert len(res_b) == 1 and res_b[0].model == "qwen-plus" and res_b[0].prompt_tokens == 222


def test_model_pricing_table_defaults_overrides_and_rounding() -> None:
    """Built-in defaults cover all 12 models, support JSON overrides, and round to 8 decimals."""
    for model_name in _REQUIRED_BUILTIN_MODELS:
        assert model_name in DEFAULT_MODEL_PRICING
        entry = DEFAULT_MODEL_PRICING[model_name]
        assert isinstance(entry, ModelPricing)
        assert entry.prompt_per_1m_usd >= 0.0
        assert entry.completion_per_1m_usd >= 0.0

    default_table = ModelPricingTable.from_json("   ")
    assert default_table.get_pricing("deepseek-chat") == DEFAULT_MODEL_PRICING["deepseek-chat"]
    assert default_table.get_pricing("DEEPSEEK-CHAT") == DEFAULT_MODEL_PRICING["deepseek-chat"]
    assert default_table.get_pricing("unknown-custom-model") == DEFAULT_MODEL_PRICING["_default"]

    # Both short (`prompt`/`completion`) and explicit (`prompt_per_1m_usd`/`completion_per_1m_usd`)
    override_json = json.dumps(
        {
            "deepseek-chat": {"prompt": 1.0, "completion": 2.0},
            "custom-embed": {"prompt_per_1m_usd": 0.123456789},
            "custom-llm": {"prompt_per_1m_usd": 0.5, "completion_per_1m_usd": 1.5},
        }
    )
    table = ModelPricingTable.from_json(override_json)
    assert table.compute_cost_usd("deepseek-chat", 1_000_000, 500_000) == 2.0
    assert table.compute_cost_usd("custom-embed", 1, 0) == 0.00000012
    assert table.compute_cost_usd("custom-embed", 0, 0) == 0.0
    assert table.compute_cost_usd("custom-embed", 1000, 0) == round(
        1000 * 0.123456789 / 1_000_000.0, 8
    )
    assert table.compute_cost_usd("custom-llm", 333, 667) == round(
        (333 * 0.5 + 667 * 1.5) / 1_000_000.0, 8
    )
    # Non-overridden defaults remain intact
    assert table.get_pricing("BAAI/bge-m3") == DEFAULT_MODEL_PRICING["BAAI/bge-m3"]


@pytest.mark.parametrize(
    "bad_json",
    [
        "{not-json",
        "[]",
        '"string"',
        "123",
        '{"deepseek-chat": "not-an-object"}',
        '{"deepseek-chat": []}',
        '{"deepseek-chat": {}}',
        '{"": {"prompt": 1.0}}',
        '{"deepseek-chat": {"prompt": true, "completion": 1.0}}',
        '{"deepseek-chat": {"prompt": 1.0, "completion": false}}',
        '{"deepseek-chat": {"prompt": -0.01, "completion": 1.0}}',
        '{"deepseek-chat": {"prompt": 1.0, "completion": -1.0}}',
        '{"deepseek-chat": {"prompt": "0.5", "completion": 1.0}}',
        '{"deepseek-chat": {"prompt": null, "completion": 1.0}}',
        '{"deepseek-chat": {"prompt": 1.0, "unexpected": 2.0}}',
        '{"deepseek-chat": {"prompt": NaN}}',
        '{"deepseek-chat": {"prompt": Infinity}}',
        '{"deepseek-chat": {"prompt": -Infinity}}',
    ],
)
def test_model_pricing_table_rejects_invalid_json_with_configuration_error(bad_json: str) -> None:
    """Invalid pricing JSON, non-object entries, booleans, negative or non-finite raise."""
    with pytest.raises(ConfigurationError):
        ModelPricingTable.from_json(bad_json)


def test_estimate_tokens_and_utc_month_helpers() -> None:
    """Verify deterministic token estimation and UTC calendar month boundaries."""
    assert estimate_tokens("") == 0
    assert estimate_tokens("   \t\n  ") == 0
    assert estimate_tokens("a") == 1
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2
    assert estimate_tokens("你好世界测试") == 2

    mid = datetime(2026, 3, 15, 14, 30, 45, 500000, tzinfo=UTC)
    assert utc_month_start(mid) == datetime(2026, 3, 1, 0, 0, 0, tzinfo=UTC)
    expected_mid_secs = math.ceil(
        (datetime(2026, 4, 1, 0, 0, 0, tzinfo=UTC) - mid).total_seconds()
    )
    assert seconds_until_next_utc_month(mid) == expected_mid_secs

    # Year rollover: Dec 31 23:59:59.900 UTC -> next month is Jan 1 next year (>= 1s)
    dec_end = datetime(2026, 12, 31, 23, 59, 59, 900000, tzinfo=UTC)
    assert utc_month_start(dec_end) == datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
    assert seconds_until_next_utc_month(dec_end) == 1

    # Non-UTC offset timezone (UTC+8 at 2026-04-01 02:00+08:00 is still March 31 18:00 UTC)
    shanghai = timezone(timedelta(hours=8))
    local_dt = datetime(2026, 4, 1, 2, 0, 0, tzinfo=shanghai)
    assert utc_month_start(local_dt) == datetime(2026, 3, 1, 0, 0, 0, tzinfo=UTC)
    assert seconds_until_next_utc_month(local_dt) == 6 * 3600

    # Naive datetime treated as UTC
    naive_leap = datetime(2028, 2, 28, 12, 0, 0)
    assert utc_month_start(naive_leap) == datetime(2028, 2, 1, 0, 0, 0, tzinfo=UTC)
    assert seconds_until_next_utc_month(naive_leap) == 36 * 3600

    # Default now=None works and always returns >= 1
    assert utc_month_start().tzinfo == UTC
    assert seconds_until_next_utc_month() >= 1


def test_metrics_registry_prometheus_format_zero_pii_escaping_and_thread_safety() -> None:
    """MetricsRegistry emits valid Prometheus 0.0.4 text with zero PII labels & thread safety."""
    assert "text/plain" in PROMETHEUS_CONTENT_TYPE
    assert "version=0.0.4" in PROMETHEUS_CONTENT_TYPE

    # Signature audit: no method may accept tenant_id, user_id, subject_id, or space_id
    forbidden_params = {"tenant_id", "user_id", "subject_id", "space_id"}
    for method_name in (
        "inc_http_request",
        "observe_http_duration",
        "record_model_usage",
        "inc_quota_rejection",
        "inc_cache_event",
        "inc_erasure",
    ):
        sig = inspect.signature(getattr(MetricsRegistry, method_name))
        assert forbidden_params.isdisjoint(sig.parameters.keys()), method_name

    reg = MetricsRegistry()
    # Fresh registry still renders valid # HELP / # TYPE metadata
    empty_out = reg.render_prometheus()
    assert "# HELP memohub_http_requests_total" in empty_out
    assert "# TYPE memohub_http_requests_total counter" in empty_out
    assert "# TYPE memohub_http_request_duration_seconds histogram" in empty_out

    reg.inc_http_request("get", 200)
    reg.inc_http_request("POST", 429)
    reg.inc_http_request("WEIRD_VERB", 999)
    reg.observe_http_duration("GET", 200, 0.042)
    reg.observe_http_duration("GET", 200, 0.75)
    reg.observe_http_duration("GET", 200, float("nan"))  # ignored safely
    reg.record_model_usage(
        "extract",
        'deepseek-chat\\"v1\nline',
        prompt_tokens=100,
        completion_tokens=40,
        total_tokens=140,
        cost_usd=0.000071,
        estimated=False,
    )
    reg.inc_quota_rejection("qps")
    reg.inc_cache_event("profile", "hit")
    reg.inc_erasure("completed")

    text = reg.render_prometheus()
    assert text.endswith("\n")
    for pii_label in ("tenant_id=", "user_id=", "subject_id=", "space_id="):
        assert pii_label not in text

    # HTTP method allowlist and status_class bucketing
    assert 'memohub_http_requests_total{method="GET",status_class="2xx"} 1' in text
    assert 'memohub_http_requests_total{method="POST",status_class="4xx"} 1' in text
    assert 'memohub_http_requests_total{method="OTHER",status_class="other"} 1' in text

    # Histogram buckets monotonic + exact count & sum
    assert (
        'memohub_http_request_duration_seconds_bucket{method="GET",status_class="2xx",le="0.05"} 1'
        in text
    )
    assert (
        'memohub_http_request_duration_seconds_bucket{method="GET",status_class="2xx",le="1"} 2'
        in text
    )
    assert (
        'memohub_http_request_duration_seconds_bucket{method="GET",status_class="2xx",le="+Inf"} 2'
        in text
    )
    assert 'memohub_http_request_duration_seconds_count{method="GET",status_class="2xx"} 2' in text

    # Escaped model label value (backslash, quote, newline) + deterministic label sorting
    expected_escaped = r'deepseek-chat\\\"v1\nline'
    assert (
        f'memohub_model_calls_total{{estimated="false",model="{expected_escaped}",'
        f'operation="extract"}} 1' in text
    )
    assert (
        f'memohub_model_tokens_total{{estimated="false",model="{expected_escaped}",'
        f'operation="extract"}} 140' in text
    )
    assert 'memohub_quota_rejections_total{dimension="qps"} 1' in text
    assert 'memohub_cache_events_total{kind="profile",result="hit"} 1' in text
    assert 'memohub_erasure_requests_total{status="completed"} 1' in text

    # Every non-comment line matches valid Prometheus 0.0.4 sample syntax
    sample_re = re.compile(
        r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{[a-zA-Z_][a-zA-Z0-9_]*=\"(?:[^\"\\\n]|\\[\"\\n])*\""
        r"(?:,[a-zA-Z_][a-zA-Z0-9_]*=\"(?:[^\"\\\n]|\\[\"\\n])*\")*\})? "
        r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$"
    )
    for line in text.splitlines():
        if not line or line.startswith("# "):
            continue
        assert sample_re.match(line), f"Invalid Prometheus sample line: {line!r}"

    # Thread-safety check under concurrent updates
    concurrent_reg = MetricsRegistry()

    def _bump(idx: int) -> None:
        concurrent_reg.inc_http_request("POST", 200)
        concurrent_reg.observe_http_duration("POST", 200, 0.01)
        concurrent_reg.record_model_usage(
            "embed",
            "BAAI/bge-m3",
            prompt_tokens=10,
            completion_tokens=0,
            total_tokens=10,
            cost_usd=0.000001,
            estimated=(idx % 2 == 0),
        )
        concurrent_reg.inc_quota_rejection("monthly_tokens")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_bump, range(200)))

    c_text = concurrent_reg.render_prometheus()
    assert 'memohub_http_requests_total{method="POST",status_class="2xx"} 200' in c_text
    assert 'memohub_http_request_duration_seconds_count{method="POST",status_class="2xx"} 200' in (
        c_text
    )
    assert 'memohub_quota_rejections_total{dimension="monthly_tokens"} 200' in c_text


@pytest.mark.asyncio
async def test_model_router_emits_real_usage_non_invasively_across_all_methods() -> None:
    """ModelRouter emits CapturedModelUsage(estimated=False) on embed/extract/dream/reflect."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(
                200,
                json={
                    "model": "BAAI/bge-m3",
                    "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}],
                    "usage": {"prompt_tokens": 18, "total_tokens": 18},
                },
            )
        payload = json.loads(request.content.decode("utf-8"))
        sys_prompt = payload["messages"][0]["content"]
        if "consolidation" in sys_prompt:
            content = json.dumps(
                {
                    "observations": [
                        {
                            "text": "User prefers uv",
                            "summary_l0": "Prefers uv",
                            "parent_indices": [1],
                            "confidence": 0.9,
                        }
                    ]
                }
            )
            usage = {"prompt_tokens": 210, "completion_tokens": 45, "total_tokens": 255}
        elif "question-answering" in sys_prompt:
            content = json.dumps(
                {"answer": "User prefers uv.", "cited_indices": [1], "confidence": 0.95}
            )
            usage = {"prompt_tokens": 150, "completion_tokens": 30, "total_tokens": 180}
        else:
            content = json.dumps(
                {
                    "add": [{"text": "Alice uses uv", "fact_type": "preference"}],
                    "invalidate_indices": [],
                    "profile_static": [],
                    "profile_dynamic": [],
                }
            )
            usage = {"prompt_tokens": 320, "completion_tokens": 64, "total_tokens": 384}
        return httpx.Response(
            200,
            json={
                "model": "deepseek-chat",
                "choices": [{"message": {"content": content}}],
                "usage": usage,
            },
        )

    cfg = Settings(
        _env_file=None,
        llm_api_key="test-llm-key",
        llm_model="deepseek-chat",
        embedding_api_key="test-embed-key",
        embedding_model="BAAI/bge-m3",
        embedding_dim=4,
    )
    router = ModelRouter(cfg, transport=httpx.MockTransport(handler))

    with capture_model_usage() as captured:
        await router.embed(["hello world"])
        await router.extract_facts_and_profile("Alice uses uv", [])
        await router.consolidate([(1, "Alice uses uv")])
        await router.reflect("What tool?", [(1, "Alice uses uv")])

    assert captured == [
        CapturedModelUsage(18, 0, 18, "BAAI/bge-m3", False),
        CapturedModelUsage(320, 64, 384, "deepseek-chat", False),
        CapturedModelUsage(210, 45, 255, "deepseek-chat", False),
        CapturedModelUsage(150, 30, 180, "deepseek-chat", False),
    ]

    # Malformed/bool upstream usage MUST be ignored silently without breaking calls
    def bad_usage_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}],
                "usage": {"prompt_tokens": True, "completion_tokens": -5, "total_tokens": "bad"},
            },
        )

    bad_router = ModelRouter(cfg, transport=httpx.MockTransport(bad_usage_handler))
    with capture_model_usage() as bad_captured:
        vecs = await bad_router.embed(["still succeeds"])
    assert len(vecs) == 1
    assert bad_captured == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra_body", "expected"),
    [
        (
            {"usage": {"prompt_tokens": 90, "total_tokens": 90}},
            CapturedModelUsage(90, 0, 90, "BAAI/bge-reranker-v2-m3", False),
        ),
        (
            {"meta": {"tokens": {"input_tokens": 135, "output_tokens": 0}}},
            CapturedModelUsage(135, 0, 135, "BAAI/bge-reranker-v2-m3", False),
        ),
        (
            {"meta": {"billed_units": {"search_units": 2}}},
            CapturedModelUsage(2, 0, 2, "BAAI/bge-reranker-v2-m3", False),
        ),
        (
            {
                "meta": {
                    "tokens": {"input_tokens": 200},
                    "billed_units": {"search_units": 1},
                }
            },
            CapturedModelUsage(200, 0, 200, "BAAI/bge-reranker-v2-m3", False),
        ),
        (
            {"meta": {"tokens": {"input_tokens": True}, "billed_units": {"search_units": -1}}},
            None,
        ),
    ],
)
async def test_rerank_client_emits_real_usage_from_usage_or_meta(
    extra_body: dict[str, Any],
    expected: CapturedModelUsage | None,
) -> None:
    """RerankClient emits usage from usage, meta.tokens, or meta.billed_units.search_units."""
    cfg = Settings(
        _env_file=None,
        enable_rerank=True,
        rerank_base_url="https://rerank.example/v1",
        rerank_api_key="sk-rerank-test",
        rerank_model="BAAI/bge-reranker-v2-m3",
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = {"results": [{"index": 0, "relevance_score": 0.9}]}
        body.update(extra_body)
        return httpx.Response(200, json=body)

    client = RerankClient(cfg, transport=httpx.MockTransport(handler))
    with capture_model_usage() as captured:
        ranked = await client.rerank("query", ["doc 1"])
    assert ranked == [(0, 0.9)]
    if expected is None:
        assert captured == []
    else:
        assert captured == [expected]

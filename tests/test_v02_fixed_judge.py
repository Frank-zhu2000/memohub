"""v0.2 M4 TDD tests: Independent FixedJudgeClient, MEMOHUB_JUDGE_* settings, and AST hygiene."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from memohub.config import Settings
from memohub.exceptions import ConfigurationError

REPO_ROOT = Path(__file__).resolve().parent.parent
EVAL_JUDGE_PATH = REPO_ROOT / "src" / "memohub" / "eval_judge.py"
ENV_EXAMPLE_PATH = REPO_ROOT / ".env.example"

_WINDOWS_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[/\\]")
_LONG_SK_SECRET_RE = re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")


def _clear_judge_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    for var in (
        "MEMOHUB_JUDGE_BASE_URL",
        "MEMOHUB_JUDGE_API_KEY",
        "MEMOHUB_JUDGE_MODEL",
        "MEMOHUB_JUDGE_TIMEOUT_S",
    ):
        monkeypatch.delenv(var, raising=False)


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "llm_base_url": "https://primary-llm.example/v1",
        "llm_api_key": "sk-primary-llm-secret-000",
        "llm_model": "deepseek-chat",
        "embedding_api_key": "sk-primary-emb-secret-000",
        "judge_base_url": "https://judge-provider.example/v1/",
        "judge_api_key": "sk-judge-independent-secret-999",
        "judge_model": "judge-fixed-v1",
        "judge_timeout_s": 45.0,
    }
    defaults.update(overrides)
    return Settings.model_validate(defaults)


def test_settings_judge_fields_defaults_and_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify Settings defines MEMOHUB_JUDGE_* defaults, env bindings, and timeout > 0."""
    _clear_judge_env(monkeypatch, tmp_path)

    cfg = Settings()
    assert cfg.judge_base_url == ""
    assert cfg.judge_api_key == ""
    assert cfg.judge_model == ""
    assert cfg.judge_timeout_s == 60.0

    monkeypatch.setenv("MEMOHUB_JUDGE_BASE_URL", "https://judge.example/v1")
    monkeypatch.setenv("MEMOHUB_JUDGE_API_KEY", "sk-judge-env-123")
    monkeypatch.setenv("MEMOHUB_JUDGE_MODEL", "judge-model-x")
    monkeypatch.setenv("MEMOHUB_JUDGE_TIMEOUT_S", "35.5")

    configured = Settings()
    assert configured.judge_base_url == "https://judge.example/v1"
    assert configured.judge_api_key == "sk-judge-env-123"
    assert configured.judge_model == "judge-model-x"
    assert configured.judge_timeout_s == 35.5

    monkeypatch.setenv("MEMOHUB_JUDGE_TIMEOUT_S", "0")
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize(
    ("overrides", "expected_fragment"),
    [
        ({"judge_api_key": ""}, "MEMOHUB_JUDGE_API_KEY"),
        ({"judge_api_key": "   "}, "MEMOHUB_JUDGE_API_KEY"),
        ({"judge_model": ""}, "MEMOHUB_JUDGE_MODEL"),
        ({"judge_model": "   "}, "MEMOHUB_JUDGE_MODEL"),
        ({"judge_base_url": ""}, "MEMOHUB_JUDGE_BASE_URL"),
        ({"judge_base_url": "   "}, "MEMOHUB_JUDGE_BASE_URL"),
        ({"judge_base_url": "ftp://judge.example/v1"}, "MEMOHUB_JUDGE_BASE_URL"),
        ({"judge_base_url": "https:///v1"}, "MEMOHUB_JUDGE_BASE_URL"),
        ({"judge_base_url": "https://judge.example:badport/v1"}, "MEMOHUB_JUDGE_BASE_URL"),
    ],
)
def test_fixed_judge_fails_fast_without_primary_llm_fallback(
    overrides: dict[str, Any],
    expected_fragment: str,
) -> None:
    """Missing/invalid MEMOHUB_JUDGE_* raises ConfigurationError even if MEMOHUB_LLM_* is set."""
    from memohub.eval_judge import FixedJudgeClient

    cfg = _make_settings(**overrides)

    def _forbid_http(_timeout: float) -> httpx.AsyncClient:
        raise AssertionError("HTTP client factory must not be invoked on invalid configuration")

    with pytest.raises(ConfigurationError) as exc_info:
        FixedJudgeClient(cfg, client_factory=_forbid_http)

    message = str(exc_info.value)
    assert expected_fragment in message
    assert cfg.llm_api_key not in message
    if cfg.judge_api_key.strip():
        assert cfg.judge_api_key not in message


async def test_fixed_judge_score_case_uses_independent_auth_temperature_zero_and_parses_json() -> (
    None
):
    """FixedJudgeClient calls /chat/completions with temperature=0 and independent Judge auth."""
    from memohub.eval_judge import FixedJudgeClient, JudgeCaseScore

    cfg = _make_settings()
    seen_timeouts: list[float] = []
    seen_requests: list[tuple[str, str, dict[str, str], dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append(
            (
                request.method,
                str(request.url),
                dict(request.headers),
                body,
            )
        )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "score": 0.94,
                                    "verdict": "pass",
                                    "reason": "Observed recall satisfies all semantic criteria.",
                                }
                            )
                        }
                    }
                ]
            },
        )

    def factory(timeout: float) -> httpx.AsyncClient:
        seen_timeouts.append(timeout)
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            timeout=timeout,
            trust_env=False,
        )

    client = FixedJudgeClient(cfg, client_factory=factory)
    assert client.model_name == "judge-fixed-v1"

    result = await client.score_case(
        case_id="Q6-01",
        title="Slot CAS create and increment",
        category="Q6_slots_and_events",
        criteria=["Slot version increments from 1 to 2", "No cross-tenant leakage"],
        observed_output="slot=deploy.region value=ap-southeast-1 version=2",
    )

    assert isinstance(result, JudgeCaseScore)
    assert result.case_id == "Q6-01"
    assert result.score == 0.94
    assert result.verdict == "pass"
    assert "satisfies all semantic criteria" in result.reason

    assert seen_timeouts == [45.0]
    assert len(seen_requests) == 1
    method, url, headers, payload = seen_requests[0]
    assert method == "POST"
    assert url == "https://judge-provider.example/v1/chat/completions"
    assert headers.get("authorization") == f"Bearer {cfg.judge_api_key}"
    assert cfg.llm_api_key not in json.dumps(headers)
    assert payload["model"] == "judge-fixed-v1"
    assert payload["temperature"] == 0
    assert payload["response_format"] == {"type": "json_object"}
    assert len(payload["messages"]) == 2
    assert payload["messages"][0]["role"] == "system"
    assert payload["messages"][1]["role"] == "user"
    assert "Q6-01" in payload["messages"][1]["content"]
    assert "Slot version increments from 1 to 2" in payload["messages"][1]["content"]
    assert "ap-southeast-1" in payload["messages"][1]["content"]


@pytest.mark.parametrize(
    ("raw_content", "expected_score", "expected_verdict"),
    [
        (
            '```json\n{"score": 1.15, "verdict": "PASS", "reason": "Clamped high score"}\n```',
            1.0,
            "pass",
        ),
        (
            'Evaluation result:\n{"score": -0.25, "verdict": "Fail", "reason": "Clamped low"}',
            0.0,
            "fail",
        ),
        (
            '```\n{"score": "0.86", "verdict": "pass", "reason": "Numeric string ok"}\n```',
            0.86,
            "pass",
        ),
    ],
)
async def test_fixed_judge_score_case_strips_fences_and_clamps_scores(
    raw_content: str,
    expected_score: float,
    expected_verdict: str,
) -> None:
    """score_case tolerantly strips markdown code fences, clamps scores, and normalizes verdict."""
    from memohub.eval_judge import FixedJudgeClient

    cfg = _make_settings()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": raw_content}}]},
        )

    client = FixedJudgeClient(
        cfg,
        client_factory=lambda timeout: httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            timeout=timeout,
            trust_env=False,
        ),
    )
    score = await client.score_case(
        case_id="Q1-01",
        title="Preference recall",
        category="Q1_preference",
        criteria=["Must retain user preference"],
        observed_output="User prefers uv over pip.",
    )
    assert score.score == expected_score
    assert score.verdict == expected_verdict


async def test_fixed_judge_redacts_api_key_on_http_transport_and_parse_errors() -> None:
    """Any raised RuntimeError/ValueError or reason text must NEVER leak judge_api_key."""
    from memohub.eval_judge import FixedJudgeClient

    secret = "sk-judge-top-secret-leak-probe-777"
    cfg = _make_settings(judge_api_key=secret)

    # 1. HTTP error echoing secret in body
    def http_error_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"Unauthorized for key {secret}")

    client_http = FixedJudgeClient(
        cfg,
        client_factory=lambda timeout: httpx.AsyncClient(
            transport=httpx.MockTransport(http_error_handler),
            timeout=timeout,
            trust_env=False,
        ),
    )
    with pytest.raises(RuntimeError) as http_exc:
        await client_http.score_case(
            case_id="ERR-HTTP",
            title="HTTP error",
            category="Q1_preference",
            criteria=["c1"],
            observed_output="out",
        )
    assert secret not in str(http_exc.value)
    assert http_exc.value.__cause__ is None

    # 2. Transport error echoing secret
    def transport_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Connection failed with {secret}", request=request)

    client_net = FixedJudgeClient(
        cfg,
        client_factory=lambda timeout: httpx.AsyncClient(
            transport=httpx.MockTransport(transport_error_handler),
            timeout=timeout,
            trust_env=False,
        ),
    )
    with pytest.raises(RuntimeError) as net_exc:
        await client_net.score_case(
            case_id="ERR-NET",
            title="Net error",
            category="Q1_preference",
            criteria=["c1"],
            observed_output="out",
        )
    assert secret not in str(net_exc.value)
    assert "[REDACTED]" in str(net_exc.value)
    assert net_exc.value.__cause__ is None

    # 3. Malformed payloads echoing secret must raise ValueError without leaking secret
    invalid_bodies: list[dict[str, Any]] = [
        {"choices": []},
        {"choices": [{"message": {"content": ""}}]},
        {"choices": [{"message": {"content": f"not json {secret}"}}]},
        {"choices": [{"message": {"content": json.dumps(["not", "an", "object"])}}]},
        {"choices": [{"message": {"content": json.dumps({"score": True, "verdict": "pass"})}}]},
        {
            "choices": [
                {"message": {"content": json.dumps({"score": "nan", "verdict": "pass"})}}
            ]
        },
        {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {"score": 0.9, "verdict": f"invalid-{secret}", "reason": "bad"}
                        )
                    }
                }
            ]
        },
    ]
    for idx, body in enumerate(invalid_bodies):
        def bad_handler(_request: httpx.Request, payload: dict[str, Any] = body) -> httpx.Response:
            return httpx.Response(200, json=payload)

        client_bad = FixedJudgeClient(
            cfg,
            client_factory=lambda timeout, h=bad_handler: httpx.AsyncClient(
                transport=httpx.MockTransport(h),
                timeout=timeout,
                trust_env=False,
            ),
        )
        with pytest.raises(ValueError) as bad_exc:
            await client_bad.score_case(
                case_id=f"ERR-PARSE-{idx}",
                title="Malformed response",
                category="Q1_preference",
                criteria=["c1"],
                observed_output="out",
            )
        assert secret not in str(bad_exc.value)
        assert bad_exc.value.__cause__ is None

    # 3b. HTTP 200 with non-JSON body echoing secret must raise ValueError without leaking secret
    def non_json_body_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=f"<html>Gateway error {secret}</html>")

    client_non_json = FixedJudgeClient(
        cfg,
        client_factory=lambda timeout: httpx.AsyncClient(
            transport=httpx.MockTransport(non_json_body_handler),
            timeout=timeout,
            trust_env=False,
        ),
    )
    with pytest.raises(ValueError) as non_json_exc:
        await client_non_json.score_case(
            case_id="ERR-NONJSON",
            title="Non-JSON body",
            category="Q1_preference",
            criteria=["c1"],
            observed_output="out",
        )
    assert secret not in str(non_json_exc.value)
    assert non_json_exc.value.__cause__ is None

    # 4. Valid response whose reason echoes secret must redact reason
    def echo_reason_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "score": 0.9,
                                    "verdict": "pass",
                                    "reason": f"Checked using {secret}",
                                }
                            )
                        }
                    }
                ]
            },
        )

    client_redact = FixedJudgeClient(
        cfg,
        client_factory=lambda timeout: httpx.AsyncClient(
            transport=httpx.MockTransport(echo_reason_handler),
            timeout=timeout,
            trust_env=False,
        ),
    )
    score = await client_redact.score_case(
        case_id="REDACT-01",
        title="Reason redaction",
        category="Q1_preference",
        criteria=["c1"],
        observed_output="out",
    )
    assert secret not in score.reason
    assert "[REDACTED]" in score.reason


async def test_fixed_judge_loopback_and_cidr_no_proxy_safe_client_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default client builder bypasses env proxies for loopback and handles CIDR NO_PROXY safely."""
    from memohub.eval_judge import _create_async_client

    # 1. Loopback URL uses trust_env=False even when proxy env vars exist
    monkeypatch.setenv("HTTP_PROXY", "http://10.0.0.1:8888")
    monkeypatch.setenv("NO_PROXY", "::1/128,127.0.0.0/8")
    loopback_client = _create_async_client(
        "http://127.0.0.1:9000/v1/chat/completions",
        timeout=15.0,
    )
    try:
        assert loopback_client._trust_env is False
    finally:
        await loopback_client.aclose()

    # 2. Simulate httpx.InvalidURL from CIDR NO_PROXY on non-loopback host
    real_async_client = httpx.AsyncClient
    calls: list[dict[str, Any]] = []

    def flaky_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        calls.append(dict(kwargs))
        if kwargs.get("trust_env") is True:
            raise httpx.InvalidURL("Invalid port in NO_PROXY CIDR ::1/128")
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("memohub.eval_judge.httpx.AsyncClient", flaky_async_client)
    monkeypatch.setenv("NO_PROXY", "::1/128,judge.internal")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp:8080")

    fallback_client = _create_async_client(
        "https://judge.internal/v1/chat/completions",
        timeout=20.0,
    )
    try:
        assert isinstance(fallback_client, real_async_client)
        assert any(c.get("trust_env") is True for c in calls)
        assert calls[-1].get("trust_env") is False
        assert "proxy" not in calls[-1]
    finally:
        await fallback_client.aclose()


def test_summarize_judge_scores_and_threshold() -> None:
    """summarize_judge_scores handles empty and populated score lists accurately."""
    from memohub.eval_judge import (
        JUDGE_PASS_SCORE_THRESHOLD,
        JudgeCaseScore,
        summarize_judge_scores,
    )

    assert JUDGE_PASS_SCORE_THRESHOLD == 0.85

    empty = summarize_judge_scores([], judge_model="judge-v1")
    assert empty == {
        "judge_model": "judge-v1",
        "judge_evaluated_cases": 0,
        "judge_mean_score": 0.0,
        "judge_pass_rate": 0.0,
    }

    scores = [
        JudgeCaseScore(case_id="C1", score=0.95, verdict="pass", reason="good"),
        JudgeCaseScore(case_id="C2", score=0.88, verdict="pass", reason="good"),
        JudgeCaseScore(case_id="C3", score=0.60, verdict="fail", reason="missed"),
    ]
    summary = summarize_judge_scores(scores, judge_model="judge-v1")
    assert summary == {
        "judge_model": "judge-v1",
        "judge_evaluated_cases": 3,
        "judge_mean_score": round((0.95 + 0.88 + 0.60) / 3, 4),
        "judge_pass_rate": round(2 / 3, 4),
    }


def test_eval_judge_ast_hygiene_and_env_example_placeholders() -> None:
    """eval_judge.py preserves thin-shell AST hygiene and .env.example documents safe judge vars."""
    assert EVAL_JUDGE_PATH.is_file(), f"Missing {EVAL_JUDGE_PATH}"
    tree = ast.parse(EVAL_JUDGE_PATH.read_text(encoding="utf-8"), filename=str(EVAL_JUDGE_PATH))
    forbidden_prefixes = (
        "memohub.core",
        "memohub.storage",
        "sqlite3",
        "sqlite_vec",
        "psycopg",
        "jieba",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden_prefixes), (
                    f"Forbidden import {alias.name!r} in eval_judge.py"
                )
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith(forbidden_prefixes), (
                f"Forbidden import from {mod!r} in eval_judge.py"
            )
        elif isinstance(node, ast.Attribute):
            assert node.attr != "repo", "eval_judge.py must not access .repo directly"

    env_text = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
    assert (
        "# ==================== Independent Fixed Judge (Optional --live --judge) "
        "====================" in env_text
    )
    for key in (
        "MEMOHUB_JUDGE_BASE_URL=",
        "MEMOHUB_JUDGE_API_KEY=",
        "MEMOHUB_JUDGE_MODEL=",
        "MEMOHUB_JUDGE_TIMEOUT_S=",
    ):
        assert key in env_text, f"Missing {key} in .env.example"
    assert not _WINDOWS_DRIVE_PATH_RE.search(env_text)
    assert not _LONG_SK_SECRET_RE.search(env_text)

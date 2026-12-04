"""Independent fail-fast Fixed Judge client and scoring models for MemoHub evaluation."""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field

from memohub.config import Settings
from memohub.exceptions import ConfigurationError

JUDGE_PASS_SCORE_THRESHOLD: float = 0.85

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*)```", re.IGNORECASE)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_JUDGE_SYSTEM_PROMPT = """\
You are a strict, independent semantic evaluation judge for the MemoHub benchmark.
Evaluate whether the observed system output satisfies every expected criterion for the benchmark
case, paying special attention to accuracy, temporal validity, structured slot integrity,
approval/retraction state, and zero cross-tenant or private-memory leakage.

Return ONLY a raw valid JSON object with exactly these keys and no extra commentary:
- "score": float between 0.0 and 1.0 (1.0 = fully satisfies all criteria; >= 0.85 = pass)
- "verdict": "pass" or "fail"
- "reason": concise one-sentence explanation grounded in the criteria and observed output"""


class JudgeCaseScore(BaseModel):
    """Structured semantic score emitted by the Fixed Judge for a single benchmark case."""

    case_id: str
    score: float = Field(ge=0.0, le=1.0)
    verdict: Literal["pass", "fail"]
    reason: str = ""


def summarize_judge_scores(
    scores: list[JudgeCaseScore],
    *,
    judge_model: str,
) -> dict[str, Any]:
    """Aggregate per-case JudgeCaseScore records into a summary scorecard dictionary."""
    count = len(scores)
    if count == 0:
        return {
            "judge_model": judge_model,
            "judge_evaluated_cases": 0,
            "judge_mean_score": 0.0,
            "judge_pass_rate": 0.0,
        }
    mean_score = sum(item.score for item in scores) / count
    pass_count = sum(1 for item in scores if item.verdict == "pass")
    return {
        "judge_model": judge_model,
        "judge_evaluated_cases": count,
        "judge_mean_score": round(mean_score, 4),
        "judge_pass_rate": round(pass_count / count, 4),
    }


def _is_loopback_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def _host_matches_no_proxy(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    if not host:
        return False
    host_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        host_ip = ipaddress.ip_address(host)
    except ValueError:
        host_ip = None

    raw = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    for raw_entry in raw.split(","):
        entry = raw_entry.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        if "/" in entry:
            if host_ip is not None:
                try:
                    network = ipaddress.ip_network(entry, strict=False)
                except ValueError:
                    continue
                if host_ip.version == network.version and host_ip in network:
                    return True
            continue
        if entry.startswith("[") and "]" in entry:
            entry = entry[1 : entry.index("]")]
        elif ":" in entry and entry.count(":") == 1:
            entry = entry.split(":", 1)[0]
        if entry.startswith("."):
            if host == entry[1:] or host.endswith(entry):
                return True
        elif host == entry or host.endswith(f".{entry}"):
            return True
    return False


def _create_async_client(url: str, *, timeout: float) -> httpx.AsyncClient:
    """Build an httpx.AsyncClient resilient to loopback proxies and CIDR NO_PROXY entries."""
    if _is_loopback_url(url):
        return httpx.AsyncClient(timeout=timeout, trust_env=False)
    try:
        return httpx.AsyncClient(timeout=timeout, trust_env=True)
    except httpx.InvalidURL:
        if _host_matches_no_proxy(url):
            return httpx.AsyncClient(timeout=timeout, trust_env=False)
        scheme = urlsplit(url).scheme.lower()
        proxy_url = (
            os.environ.get("HTTPS_PROXY")
            or os.environ.get("https_proxy")
            or os.environ.get("ALL_PROXY")
            or os.environ.get("all_proxy")
            if scheme == "https"
            else os.environ.get("HTTP_PROXY")
            or os.environ.get("http_proxy")
            or os.environ.get("ALL_PROXY")
            or os.environ.get("all_proxy")
        )
        if proxy_url and proxy_url.strip():
            return httpx.AsyncClient(timeout=timeout, proxy=proxy_url.strip(), trust_env=False)
        return httpx.AsyncClient(timeout=timeout, trust_env=False)


def _strip_json_fences(raw: str) -> str:
    """Strip an anchored outer markdown code fence around JSON output."""
    text = raw.strip()
    match = _FENCED_JSON_RE.fullmatch(text)
    if match:
        return match.group(1).strip()
    return text


def _validate_judge_base_url(raw_url: str) -> str:
    stripped = raw_url.strip()
    if not stripped:
        raise ConfigurationError(
            "MEMOHUB_JUDGE_BASE_URL must be a valid http(s) URL for --judge evaluation."
        )
    try:
        parts = urlsplit(stripped)
        _ = parts.port
    except ValueError:
        raise ConfigurationError(
            "MEMOHUB_JUDGE_BASE_URL must be a valid http(s) URL for --judge evaluation."
        ) from None
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise ConfigurationError(
            "MEMOHUB_JUDGE_BASE_URL must be a valid http(s) URL for --judge evaluation."
        )
    return stripped.rstrip("/")


class FixedJudgeClient:
    """Independent OpenAI-compatible judge client with strict fail-fast validation."""

    def __init__(
        self,
        settings: Settings,
        *,
        client_factory: Callable[[float], httpx.AsyncClient] | None = None,
    ) -> None:
        api_key = settings.judge_api_key.strip()
        if not api_key:
            raise ConfigurationError(
                "MEMOHUB_JUDGE_API_KEY is required for --judge evaluation "
                "(never falls back to MEMOHUB_LLM_API_KEY)."
            )
        model = settings.judge_model.strip()
        if not model:
            raise ConfigurationError(
                "MEMOHUB_JUDGE_MODEL is required for --judge evaluation "
                "(never falls back to MEMOHUB_LLM_MODEL)."
            )
        base_url = _validate_judge_base_url(settings.judge_base_url)

        self._api_key = api_key
        self._model = model
        self._base_url = base_url
        self._timeout_s = float(settings.judge_timeout_s)
        self._client_factory = client_factory

    @property
    def model_name(self) -> str:
        """Configured independent judge model identifier."""
        return self._model

    def _redact(self, text: str) -> str:
        if self._api_key and self._api_key in text:
            return text.replace(self._api_key, "[REDACTED]")
        return text

    def _build_client(self, url: str) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory(self._timeout_s)
        return _create_async_client(url, timeout=self._timeout_s)

    def _parse_json_object(self, content: str, case_id: str) -> dict[str, Any]:
        text = content.strip()
        parsed: Any
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            cleaned = _strip_json_fences(text)
            try:
                parsed = json.loads(cleaned)
            except json.JSONDecodeError:
                start = cleaned.find("{")
                end = cleaned.rfind("}")
                if start != -1 and end > start:
                    try:
                        parsed = json.loads(cleaned[start : end + 1])
                    except json.JSONDecodeError as inner_exc:
                        detail = self._redact(str(inner_exc))
                        raise ValueError(
                            f"Judge returned invalid JSON for {case_id}: {detail}"
                        ) from None
                else:
                    detail = self._redact(str(exc))
                    raise ValueError(
                        f"Judge returned invalid JSON for {case_id}: {detail}"
                    ) from None

        if not isinstance(parsed, dict):
            raise ValueError(f"Judge response for {case_id} must be a JSON object.")
        return parsed

    async def score_case(
        self,
        *,
        case_id: str,
        title: str,
        category: str,
        criteria: list[str],
        observed_output: str,
    ) -> JudgeCaseScore:
        """Call independent /chat/completions at temperature=0 and return JudgeCaseScore."""
        if criteria:
            criteria_block = "\n".join(
                f"{idx}. {criterion}" for idx, criterion in enumerate(criteria, start=1)
            )
        else:
            criteria_block = "(none)"
        observed_block = observed_output.strip() or "(empty)"

        user_prompt = (
            f"case_id: {case_id}\n"
            f"category: {category}\n"
            f"title: {title}\n\n"
            f"expected_criteria:\n{criteria_block}\n\n"
            f"observed_output:\n{observed_block}"
        )

        url = f"{self._base_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": self._model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }

        try:
            async with self._build_client(url) as client:
                resp = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json=payload,
                )
                resp.raise_for_status()
                body = resp.json()
        except httpx.HTTPStatusError as exc:
            detail = self._redact(f"HTTP {exc.response.status_code}: {exc.response.text[:300]}")
            raise RuntimeError(f"Judge request failed for {case_id} ({detail})") from None
        except httpx.HTTPError as exc:
            detail = self._redact(str(exc))
            raise RuntimeError(f"Judge transport error for {case_id}: {detail}") from None
        except ValueError as exc:
            detail = self._redact(str(exc))
            raise ValueError(f"Judge returned non-JSON HTTP body for {case_id}: {detail}") from None

        if not isinstance(body, dict):
            raise ValueError(f"Invalid judge /chat/completions response for {case_id}.")
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError(
                f"Invalid judge /chat/completions response for {case_id}: missing choices."
            )
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ValueError(
                f"Invalid judge /chat/completions response for {case_id}: missing message."
            )
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError(
                f"Invalid judge /chat/completions response for {case_id}: empty content."
            )

        parsed = self._parse_json_object(content, case_id)

        raw_score = parsed.get("score")
        if raw_score is None or isinstance(raw_score, bool):
            raise ValueError(f"Judge response for {case_id} missing numeric 'score'.")
        try:
            score_val = float(raw_score)
        except (TypeError, ValueError):
            detail = self._redact(repr(raw_score))
            raise ValueError(
                f"Judge response for {case_id} has non-numeric 'score': {detail}"
            ) from None
        if not math.isfinite(score_val):
            raise ValueError(f"Judge response for {case_id} has non-finite 'score'.")
        clamped_score = max(0.0, min(1.0, score_val))

        raw_verdict = parsed.get("verdict")
        if not isinstance(raw_verdict, str):
            detail = self._redact(repr(raw_verdict))
            raise ValueError(
                f"Judge response for {case_id} has invalid 'verdict': {detail}"
            )
        normalized_verdict = raw_verdict.strip().lower()
        if normalized_verdict not in {"pass", "fail"}:
            detail = self._redact(repr(raw_verdict))
            raise ValueError(
                f"Judge response for {case_id} has invalid 'verdict': {detail}"
            )
        verdict: Literal["pass", "fail"] = "pass" if normalized_verdict == "pass" else "fail"

        raw_reason = parsed.get("reason")
        if raw_reason is None:
            reason = ""
        elif isinstance(raw_reason, str):
            reason = self._redact(raw_reason.strip())
        else:
            reason = self._redact(str(raw_reason).strip())

        return JudgeCaseScore(
            case_id=case_id,
            score=clamped_score,
            verdict=verdict,
            reason=reason,
        )

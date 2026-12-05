"""Tenant quota helpers, non-invasive model token capture, and USD cost calculation (v1.0-M3)."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from memohub.exceptions import ConfigurationError

_ALLOWED_PRICING_KEYS = frozenset(
    {"prompt", "completion", "prompt_per_1m_usd", "completion_per_1m_usd"}
)


@dataclass(frozen=True)
class CapturedModelUsage:
    """Single model invocation token record captured via ContextVar."""

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    model: str
    estimated: bool = False


_USAGE_CAPTURE_VAR: ContextVar[list[CapturedModelUsage] | None] = ContextVar(
    "memohub_model_usage_capture",
    default=None,
)


@contextmanager
def capture_model_usage() -> Iterator[list[CapturedModelUsage]]:
    """Nest-safe ContextVar capture scope collecting upstream model token usage."""
    captured: list[CapturedModelUsage] = []
    token = _USAGE_CAPTURE_VAR.set(captured)
    try:
        yield captured
    finally:
        _USAGE_CAPTURE_VAR.reset(token)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def emit_captured_usage(
    *,
    prompt_tokens: int,
    completion_tokens: int = 0,
    total_tokens: int | None = None,
    model: str = "",
    estimated: bool = False,
) -> None:
    """Emit captured usage into the innermost active capture context (no-op if inactive)."""
    bucket = _USAGE_CAPTURE_VAR.get()
    if bucket is None:
        return
    if not _is_strict_int(prompt_tokens) or not _is_strict_int(completion_tokens):
        return
    if total_tokens is not None and not _is_strict_int(total_tokens):
        return

    safe_prompt = max(0, prompt_tokens)
    safe_completion = max(0, completion_tokens)
    safe_total = (
        safe_prompt + safe_completion if total_tokens is None else max(0, total_tokens)
    )
    clean_model = model.strip() if isinstance(model, str) else ""
    bucket.append(
        CapturedModelUsage(
            prompt_tokens=safe_prompt,
            completion_tokens=safe_completion,
            total_tokens=safe_total,
            model=clean_model,
            estimated=bool(estimated),
        )
    )


def _non_neg_int(value: Any) -> int | None:
    if _is_strict_int(value) and value >= 0:
        return int(value)
    return None


def extract_openai_usage(body: Any) -> tuple[int, int, int | None] | None:
    """Parse real non-bool non-negative token counts from OpenAI-compatible response JSON."""
    if not isinstance(body, dict):
        return None
    usage = body.get("usage")
    if not isinstance(usage, dict):
        return None

    prompt = _non_neg_int(usage.get("prompt_tokens"))
    if prompt is None:
        prompt = _non_neg_int(usage.get("input_tokens"))
    completion = _non_neg_int(usage.get("completion_tokens"))
    if completion is None:
        completion = _non_neg_int(usage.get("output_tokens"))
    total = _non_neg_int(usage.get("total_tokens"))

    if prompt is None and completion is None and total is None:
        return None
    if prompt is None and completion is None and total is not None:
        return total, 0, total
    return (
        0 if prompt is None else prompt,
        0 if completion is None else completion,
        total,
    )


def extract_rerank_usage(body: Any) -> tuple[int, int, int | None] | None:
    """Parse real token/unit usage from OpenAI, Jina, SiliconFlow, or Cohere /rerank JSON."""
    openai_usage = extract_openai_usage(body)
    if openai_usage is not None:
        return openai_usage
    if not isinstance(body, dict):
        return None
    meta = body.get("meta")
    if not isinstance(meta, dict):
        return None

    tokens = meta.get("tokens")
    if isinstance(tokens, dict):
        prompt = _non_neg_int(tokens.get("input_tokens"))
        if prompt is None:
            prompt = _non_neg_int(tokens.get("prompt_tokens"))
        completion = _non_neg_int(tokens.get("output_tokens"))
        if completion is None:
            completion = _non_neg_int(tokens.get("completion_tokens"))
        total = _non_neg_int(tokens.get("total_tokens"))
        if prompt is not None or completion is not None or total is not None:
            if prompt is None and completion is None and total is not None:
                return total, 0, total
            return (
                0 if prompt is None else prompt,
                0 if completion is None else completion,
                total,
            )

    billed = meta.get("billed_units")
    if isinstance(billed, dict):
        prompt = _non_neg_int(billed.get("input_tokens"))
        if prompt is None:
            prompt = _non_neg_int(billed.get("prompt_tokens"))
        if prompt is None:
            prompt = _non_neg_int(billed.get("total_tokens"))
        if prompt is not None:
            return prompt, 0, prompt
        search_units = _non_neg_int(billed.get("search_units"))
        if search_units is not None:
            return search_units, 0, search_units

    return None


def _validate_price_usd(value: Any, *, field_name: str, model_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigurationError(
            f"Invalid pricing for model {model_name!r} field {field_name!r}: "
            "expected a non-negative finite number."
        )
    price = float(value)
    if not math.isfinite(price) or price < 0.0:
        raise ConfigurationError(
            f"Invalid pricing for model {model_name!r} field {field_name!r}: "
            "price must be finite and >= 0."
        )
    return price


@dataclass(frozen=True)
class ModelPricing:
    """USD per 1M prompt and completion tokens for a single model."""

    prompt_per_1m_usd: float
    completion_per_1m_usd: float

    def __post_init__(self) -> None:
        _validate_price_usd(
            self.prompt_per_1m_usd,
            field_name="prompt_per_1m_usd",
            model_name="<ModelPricing>",
        )
        _validate_price_usd(
            self.completion_per_1m_usd,
            field_name="completion_per_1m_usd",
            model_name="<ModelPricing>",
        )


DEFAULT_MODEL_PRICING: dict[str, ModelPricing] = {
    "deepseek-chat": ModelPricing(prompt_per_1m_usd=0.27, completion_per_1m_usd=1.10),
    "deepseek-reasoner": ModelPricing(prompt_per_1m_usd=0.55, completion_per_1m_usd=2.19),
    "qwen-turbo": ModelPricing(prompt_per_1m_usd=0.05, completion_per_1m_usd=0.20),
    "qwen-plus": ModelPricing(prompt_per_1m_usd=0.40, completion_per_1m_usd=1.20),
    "qwen-max": ModelPricing(prompt_per_1m_usd=1.60, completion_per_1m_usd=6.40),
    "gpt-4o-mini": ModelPricing(prompt_per_1m_usd=0.15, completion_per_1m_usd=0.60),
    "gpt-4o": ModelPricing(prompt_per_1m_usd=2.50, completion_per_1m_usd=10.00),
    "BAAI/bge-m3": ModelPricing(prompt_per_1m_usd=0.02, completion_per_1m_usd=0.0),
    "text-embedding-3-small": ModelPricing(prompt_per_1m_usd=0.02, completion_per_1m_usd=0.0),
    "text-embedding-3-large": ModelPricing(prompt_per_1m_usd=0.13, completion_per_1m_usd=0.0),
    "BAAI/bge-reranker-v2-m3": ModelPricing(prompt_per_1m_usd=0.02, completion_per_1m_usd=0.0),
    "_default": ModelPricing(prompt_per_1m_usd=0.50, completion_per_1m_usd=1.50),
}


class ModelPricingTable:
    """Lookup table mapping model names to USD/1M-token rates with JSON override support."""

    def __init__(self, overrides: Mapping[str, ModelPricing] | None = None) -> None:
        self._rates: dict[str, ModelPricing] = dict(DEFAULT_MODEL_PRICING)
        if overrides:
            for raw_model, pricing in overrides.items():
                if not isinstance(raw_model, str) or not raw_model.strip():
                    raise ConfigurationError("Model pricing override keys must be non-empty.")
                if not isinstance(pricing, ModelPricing):
                    raise ConfigurationError(
                        f"Pricing entry for {raw_model!r} must be a ModelPricing instance."
                    )
                self._rates[raw_model.strip()] = pricing
        self._lower_index: dict[str, ModelPricing] = {
            name.lower(): rate for name, rate in self._rates.items()
        }

    @classmethod
    def from_json(cls, raw: str) -> ModelPricingTable:
        """Build a pricing table merging optional MEMOHUB_MODEL_PRICING_JSON over defaults."""
        if not raw or not raw.strip():
            return cls()
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise ConfigurationError(
                f"Invalid MEMOHUB_MODEL_PRICING_JSON: malformed JSON ({exc})."
            ) from exc
        if not isinstance(parsed, dict):
            raise ConfigurationError(
                "Invalid MEMOHUB_MODEL_PRICING_JSON: root must be a JSON object mapping "
                "model names to pricing objects."
            )

        overrides: dict[str, ModelPricing] = {}
        for raw_model, entry in parsed.items():
            if not isinstance(raw_model, str) or not raw_model.strip():
                raise ConfigurationError(
                    "Invalid MEMOHUB_MODEL_PRICING_JSON: model name keys must be non-empty strings."
                )
            model_key = raw_model.strip()
            if not isinstance(entry, dict) or not entry:
                raise ConfigurationError(
                    f"Invalid MEMOHUB_MODEL_PRICING_JSON: entry for {model_key!r} must be a "
                    "non-empty JSON object."
                )
            unknown_keys = set(entry.keys()) - _ALLOWED_PRICING_KEYS
            if unknown_keys:
                raise ConfigurationError(
                    f"Invalid MEMOHUB_MODEL_PRICING_JSON: unsupported keys {sorted(unknown_keys)} "
                    f"for model {model_key!r}."
                )

            has_prompt_long = "prompt_per_1m_usd" in entry
            has_prompt_short = "prompt" in entry
            if not (has_prompt_long or has_prompt_short):
                raise ConfigurationError(
                    f"Invalid MEMOHUB_MODEL_PRICING_JSON: model {model_key!r} must specify "
                    "'prompt_per_1m_usd' or 'prompt'."
                )
            if has_prompt_long and has_prompt_short:
                raise ConfigurationError(
                    f"Invalid MEMOHUB_MODEL_PRICING_JSON: model {model_key!r} cannot specify "
                    "both 'prompt_per_1m_usd' and 'prompt'."
                )
            prompt_field = "prompt_per_1m_usd" if has_prompt_long else "prompt"
            prompt_rate = _validate_price_usd(
                entry[prompt_field], field_name=prompt_field, model_name=model_key
            )

            has_comp_long = "completion_per_1m_usd" in entry
            has_comp_short = "completion" in entry
            if has_comp_long and has_comp_short:
                raise ConfigurationError(
                    f"Invalid MEMOHUB_MODEL_PRICING_JSON: model {model_key!r} cannot specify "
                    "both 'completion_per_1m_usd' and 'completion'."
                )
            if has_comp_long or has_comp_short:
                comp_field = "completion_per_1m_usd" if has_comp_long else "completion"
                completion_rate = _validate_price_usd(
                    entry[comp_field], field_name=comp_field, model_name=model_key
                )
            else:
                completion_rate = 0.0

            overrides[model_key] = ModelPricing(
                prompt_per_1m_usd=prompt_rate,
                completion_per_1m_usd=completion_rate,
            )

        return cls(overrides=overrides)

    def get_pricing(self, model: str) -> ModelPricing:
        """Resolve pricing for exact model name, case-insensitive match, or `_default`."""
        cleaned = model.strip() if isinstance(model, str) else ""
        if cleaned:
            direct = self._rates.get(cleaned)
            if direct is not None:
                return direct
            lowered = self._lower_index.get(cleaned.lower())
            if lowered is not None:
                return lowered
        return self._rates["_default"]

    def compute_cost_usd(
        self,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> float:
        """Compute USD cost for prompt/completion token counts rounded to 8 decimals."""
        if not _is_strict_int(prompt_tokens) or not _is_strict_int(completion_tokens):
            raise ValueError("prompt_tokens and completion_tokens must be integers.")
        p = max(0, prompt_tokens)
        c = max(0, completion_tokens)
        pricing = self.get_pricing(model)
        cost = (p * pricing.prompt_per_1m_usd + c * pricing.completion_per_1m_usd) / 1_000_000.0
        return round(cost, 8)


def estimate_tokens(text: str) -> int:
    """Deterministically estimate token count from text length (0 for empty/whitespace)."""
    if not text or not text.strip():
        return 0
    return max(1, (len(text) + 3) // 4)


def _normalize_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def utc_month_start(now: datetime | None = None) -> datetime:
    """Return the UTC calendar month start (YYYY-MM-01T00:00:00Z)."""
    dt = _normalize_utc(now)
    return dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def seconds_until_next_utc_month(now: datetime | None = None) -> int:
    """Return remaining seconds until the next UTC calendar month boundary (always >= 1)."""
    dt = _normalize_utc(now)
    if dt.month == 12:
        next_start = datetime(dt.year + 1, 1, 1, 0, 0, 0, tzinfo=UTC)
    else:
        next_start = datetime(dt.year, dt.month + 1, 1, 0, 0, 0, tzinfo=UTC)
    remaining = math.ceil((next_start - dt).total_seconds())
    return max(1, int(remaining))

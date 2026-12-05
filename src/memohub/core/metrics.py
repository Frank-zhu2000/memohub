"""Zero-dependency, zero-PII thread-safe Prometheus 0.0.4 metrics registry (v1.0-M3)."""

from __future__ import annotations

import math
import threading

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_ALLOWED_HTTP_METHODS = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
)
_HTTP_DURATION_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)
_FORBIDDEN_PII_LABELS = frozenset({"tenant_id", "user_id", "subject_id", "space_id"})


def _normalize_method(method: str) -> str:
    cleaned = method.strip().upper() if isinstance(method, str) else ""
    return cleaned if cleaned in _ALLOWED_HTTP_METHODS else "OTHER"


def _status_class(status_code: int) -> str:
    if isinstance(status_code, bool) or not isinstance(status_code, int):
        return "other"
    if 100 <= status_code <= 599:
        return f"{status_code // 100}xx"
    return "other"


def _normalize_label(value: str, *, max_len: int = 128, lower: bool = False) -> str:
    if not isinstance(value, str):
        return "unknown"
    cleaned = value.strip()
    if lower:
        cleaned = cleaned.lower()
    if not cleaned:
        return "unknown"
    return cleaned[:max_len]


def _escape_label_value(value: str) -> str:
    """Escape Prometheus 0.0.4 label values (backslash, double-quote, newline)."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_labels(pairs: tuple[tuple[str, str], ...]) -> str:
    if not pairs:
        return ""
    for key, _val in pairs:
        if key in _FORBIDDEN_PII_LABELS:
            raise ValueError(f"Refusing to emit forbidden PII Prometheus label {key!r}.")
    inner = ",".join(f'{k}="{_escape_label_value(v)}"' for k, v in pairs)
    return "{" + inner + "}"


def _format_float(value: float) -> str:
    if value == 0.0:
        return "0"
    rendered = f"{value:.8f}".rstrip("0").rstrip(".")
    return rendered or "0"


def _format_bucket_bound(bound: float) -> str:
    rendered = f"{bound:g}"
    return rendered


class _HistogramState:
    __slots__ = ("bucket_counts", "total_count", "total_sum")

    def __init__(self) -> None:
        self.bucket_counts: list[int] = [0] * len(_HTTP_DURATION_BUCKETS)
        self.total_count: int = 0
        self.total_sum: float = 0.0

    def observe(self, value: float) -> None:
        self.total_count += 1
        self.total_sum += value
        for idx, upper in enumerate(_HTTP_DURATION_BUCKETS):
            if value <= upper:
                self.bucket_counts[idx] += 1


class MetricsRegistry:
    """Thread-safe zero-dependency Prometheus text exposition registry with strictly zero PII."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._http_requests: dict[tuple[str, str], int] = {}
        self._http_durations: dict[tuple[str, str], _HistogramState] = {}
        self._model_calls: dict[tuple[str, str, str], int] = {}
        self._model_prompt_tokens: dict[tuple[str, str, str], int] = {}
        self._model_completion_tokens: dict[tuple[str, str, str], int] = {}
        self._model_total_tokens: dict[tuple[str, str, str], int] = {}
        self._model_cost_usd: dict[tuple[str, str, str], float] = {}
        self._quota_rejections: dict[str, int] = {}
        self._cache_events: dict[tuple[str, str], int] = {}
        self._erasure_requests: dict[str, int] = {}

    def inc_http_request(self, method: str, status_code: int) -> None:
        """Increment HTTP request counter by normalized verb and status class."""
        key = (_normalize_method(method), _status_class(status_code))
        with self._lock:
            self._http_requests[key] = self._http_requests.get(key, 0) + 1

    def observe_http_duration(self, method: str, status_code: int, duration_s: float) -> None:
        """Observe HTTP request latency in seconds into cumulative histogram buckets."""
        if isinstance(duration_s, bool) or not isinstance(duration_s, (int, float)):
            return
        val = float(duration_s)
        if not math.isfinite(val):
            return
        val = max(0.0, val)
        key = (_normalize_method(method), _status_class(status_code))
        with self._lock:
            hist = self._http_durations.get(key)
            if hist is None:
                hist = _HistogramState()
                self._http_durations[key] = hist
            hist.observe(val)

    def record_model_usage(
        self,
        operation: str,
        model: str,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        cost_usd: float,
        estimated: bool,
    ) -> None:
        """Record a model call's count, prompt/completion/total tokens, and USD cost."""
        op_lbl = _normalize_label(operation, lower=True)
        model_lbl = _normalize_label(model, lower=False)
        est_lbl = "true" if bool(estimated) else "false"
        key = (est_lbl, model_lbl, op_lbl)

        safe_p = (
            max(0, prompt_tokens)
            if isinstance(prompt_tokens, int) and not isinstance(prompt_tokens, bool)
            else 0
        )
        safe_c = (
            max(0, completion_tokens)
            if isinstance(completion_tokens, int) and not isinstance(completion_tokens, bool)
            else 0
        )
        safe_t = (
            max(0, total_tokens)
            if isinstance(total_tokens, int) and not isinstance(total_tokens, bool)
            else safe_p + safe_c
        )
        if isinstance(cost_usd, bool) or not isinstance(cost_usd, (int, float)):
            safe_cost = 0.0
        else:
            c_val = float(cost_usd)
            safe_cost = max(0.0, c_val) if math.isfinite(c_val) else 0.0

        with self._lock:
            self._model_calls[key] = self._model_calls.get(key, 0) + 1
            self._model_prompt_tokens[key] = self._model_prompt_tokens.get(key, 0) + safe_p
            self._model_completion_tokens[key] = (
                self._model_completion_tokens.get(key, 0) + safe_c
            )
            self._model_total_tokens[key] = self._model_total_tokens.get(key, 0) + safe_t
            self._model_cost_usd[key] = self._model_cost_usd.get(key, 0.0) + safe_cost

    def inc_quota_rejection(self, dimension: str) -> None:
        """Increment quota rejection counter for a quota dimension."""
        dim_lbl = _normalize_label(dimension, lower=True)
        with self._lock:
            self._quota_rejections[dim_lbl] = self._quota_rejections.get(dim_lbl, 0) + 1

    def inc_cache_event(self, kind: str, result: str) -> None:
        """Increment hot-cache counter by cache kind and outcome result."""
        key = (_normalize_label(kind, lower=True), _normalize_label(result, lower=True))
        with self._lock:
            self._cache_events[key] = self._cache_events.get(key, 0) + 1

    def inc_erasure(self, status: str) -> None:
        """Increment right-to-be-forgotten erasure execution counter by status."""
        status_lbl = _normalize_label(status, lower=True)
        with self._lock:
            self._erasure_requests[status_lbl] = self._erasure_requests.get(status_lbl, 0) + 1

    def render_prometheus(self) -> str:
        """Render all metrics in deterministic Prometheus 0.0.4 text exposition format."""
        with self._lock:
            http_reqs = sorted(self._http_requests.items())
            http_durs = [
                (k, list(v.bucket_counts), v.total_count, v.total_sum)
                for k, v in sorted(self._http_durations.items())
            ]
            model_calls = sorted(self._model_calls.items())
            model_prompt = sorted(self._model_prompt_tokens.items())
            model_comp = sorted(self._model_completion_tokens.items())
            model_total = sorted(self._model_total_tokens.items())
            model_cost = sorted(self._model_cost_usd.items())
            quota_rej = sorted(self._quota_rejections.items())
            cache_ev = sorted(self._cache_events.items())
            erasure_req = sorted(self._erasure_requests.items())

        lines: list[str] = []

        # 1. HTTP requests counter
        lines.append("# HELP memohub_http_requests_total Total HTTP requests handled by MemoHub.")
        lines.append("# TYPE memohub_http_requests_total counter")
        for (method, status_cls), count in http_reqs:
            lbls = _format_labels((("method", method), ("status_class", status_cls)))
            lines.append(f"memohub_http_requests_total{lbls} {count}")

        # 2. HTTP request duration histogram
        lines.append(
            "# HELP memohub_http_request_duration_seconds "
            "HTTP request latency distribution in seconds."
        )
        lines.append("# TYPE memohub_http_request_duration_seconds histogram")
        for (method, status_cls), b_counts, total_count, total_sum in http_durs:
            for bound, b_count in zip(_HTTP_DURATION_BUCKETS, b_counts, strict=True):
                lbls = _format_labels(
                    (
                        ("method", method),
                        ("status_class", status_cls),
                        ("le", _format_bucket_bound(bound)),
                    )
                )
                lines.append(f"memohub_http_request_duration_seconds_bucket{lbls} {b_count}")
            inf_lbls = _format_labels(
                (("method", method), ("status_class", status_cls), ("le", "+Inf"))
            )
            lines.append(f"memohub_http_request_duration_seconds_bucket{inf_lbls} {total_count}")
            base_lbls = _format_labels((("method", method), ("status_class", status_cls)))
            lines.append(
                f"memohub_http_request_duration_seconds_sum{base_lbls} {_format_float(total_sum)}"
            )
            lines.append(f"memohub_http_request_duration_seconds_count{base_lbls} {total_count}")

        # 3. Model call count
        lines.append(
            "# HELP memohub_model_calls_total "
            "Total model calls across extract, consolidate, reflect, embed, and rerank."
        )
        lines.append("# TYPE memohub_model_calls_total counter")
        for (est, model, op), count in model_calls:
            lbls = _format_labels((("estimated", est), ("model", model), ("operation", op)))
            lines.append(f"memohub_model_calls_total{lbls} {count}")

        # 4. Model prompt tokens
        lines.append(
            "# HELP memohub_model_prompt_tokens_total "
            "Total prompt/input tokens consumed by model calls."
        )
        lines.append("# TYPE memohub_model_prompt_tokens_total counter")
        for (est, model, op), count in model_prompt:
            lbls = _format_labels((("estimated", est), ("model", model), ("operation", op)))
            lines.append(f"memohub_model_prompt_tokens_total{lbls} {count}")

        # 5. Model completion tokens
        lines.append(
            "# HELP memohub_model_completion_tokens_total "
            "Total completion/output tokens consumed by model calls."
        )
        lines.append("# TYPE memohub_model_completion_tokens_total counter")
        for (est, model, op), count in model_comp:
            lbls = _format_labels((("estimated", est), ("model", model), ("operation", op)))
            lines.append(f"memohub_model_completion_tokens_total{lbls} {count}")

        # 6. Model total tokens
        lines.append(
            "# HELP memohub_model_tokens_total Total tokens consumed by model calls."
        )
        lines.append("# TYPE memohub_model_tokens_total counter")
        for (est, model, op), count in model_total:
            lbls = _format_labels((("estimated", est), ("model", model), ("operation", op)))
            lines.append(f"memohub_model_tokens_total{lbls} {count}")

        # 7. Model USD cost
        lines.append(
            "# HELP memohub_model_cost_usd_total Total model invocation cost in USD."
        )
        lines.append("# TYPE memohub_model_cost_usd_total counter")
        for (est, model, op), cost in model_cost:
            lbls = _format_labels((("estimated", est), ("model", model), ("operation", op)))
            lines.append(f"memohub_model_cost_usd_total{lbls} {_format_float(cost)}")

        # 8. Quota rejections
        lines.append(
            "# HELP memohub_quota_rejections_total "
            "Total requests rejected by tenant quota enforcement."
        )
        lines.append("# TYPE memohub_quota_rejections_total counter")
        for dim, count in quota_rej:
            lbls = _format_labels((("dimension", dim),))
            lines.append(f"memohub_quota_rejections_total{lbls} {count}")

        # 9. Cache events
        lines.append(
            "# HELP memohub_cache_events_total Total hot-cache lookup and mutation events."
        )
        lines.append("# TYPE memohub_cache_events_total counter")
        for (kind, result), count in cache_ev:
            lbls = _format_labels((("kind", kind), ("result", result)))
            lines.append(f"memohub_cache_events_total{lbls} {count}")

        # 10. Erasure executions
        lines.append(
            "# HELP memohub_erasure_requests_total "
            "Total right-to-be-forgotten erasure executions by status."
        )
        lines.append("# TYPE memohub_erasure_requests_total counter")
        for status, count in erasure_req:
            lbls = _format_labels((("status", status),))
            lines.append(f"memohub_erasure_requests_total{lbls} {count}")

        return "\n".join(lines) + "\n"

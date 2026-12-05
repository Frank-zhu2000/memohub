"""Zero-overhead optional OTLP/HTTP JSON tracing with strict zero-PII attribute whitelist."""

from __future__ import annotations

import json
import logging
import math
import os
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import httpx

from memohub.config import Settings
from memohub.core.rerank_client import _create_async_client
from memohub.exceptions import ConfigurationError

logger = logging.getLogger(__name__)

ALLOWED_SPAN_ATTRIBUTES: frozenset[str] = frozenset(
    {
        "tenant_id",
        "space_id",
        "operation",
        "status",
        "latency_ms",
        "degraded",
        "tokens",
        "item_count",
        "hops",
        "search_mode",
        "reranked",
        "offloaded_count",
        "dropped_count",
        "http_status",
        "dry_run",
        "verified_zero",
        "decision_model_used",
    }
)


def sanitize_span_attributes(
    attrs: dict[str, Any] | None,
) -> dict[str, str | int | float | bool]:
    """Filter span attributes against ALLOWED_SPAN_ATTRIBUTES to guarantee zero PII leakage."""
    if not attrs:
        return {}
    safe: dict[str, str | int | float | bool] = {}
    for key, val in attrs.items():
        if key not in ALLOWED_SPAN_ATTRIBUTES or val is None:
            continue
        if isinstance(val, bool):
            safe[key] = val
        elif isinstance(val, int):
            safe[key] = val
        elif isinstance(val, float):
            if math.isfinite(val):
                safe[key] = round(val, 4)
        else:
            cleaned = str(val).strip()
            if len(cleaned) > 128:
                cleaned = cleaned[:128]
            safe[key] = cleaned
    return safe


def _to_otlp_attributes(attrs: dict[str, str | int | float | bool]) -> list[dict[str, Any]]:
    encoded: list[dict[str, Any]] = []
    for key in sorted(attrs):
        val = attrs[key]
        if isinstance(val, bool):
            encoded.append({"key": key, "value": {"boolValue": val}})
        elif isinstance(val, int):
            encoded.append({"key": key, "value": {"intValue": str(val)}})
        elif isinstance(val, float):
            encoded.append({"key": key, "value": {"doubleValue": val}})
        else:
            encoded.append({"key": key, "value": {"stringValue": str(val)}})
    return encoded


def _validate_otlp_endpoint(raw_endpoint: str) -> str:
    stripped = raw_endpoint.strip()
    if not stripped:
        raise ConfigurationError(
            "MEMOHUB_OTEL_EXPORTER_OTLP_ENDPOINT is required when MEMOHUB_ENABLE_OTEL=true."
        )
    try:
        parts = urlsplit(stripped)
        _ = parts.port
    except ValueError:
        raise ConfigurationError(
            "MEMOHUB_OTEL_EXPORTER_OTLP_ENDPOINT must be a valid http(s) URL."
        ) from None
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise ConfigurationError(
            "MEMOHUB_OTEL_EXPORTER_OTLP_ENDPOINT must be a valid http(s) URL."
        )
    base = stripped.rstrip("/")
    if base.endswith("/v1/traces"):
        return base
    return f"{base}/v1/traces"


def _parse_otlp_headers(raw_json: str) -> dict[str, str]:
    stripped = raw_json.strip()
    if not stripped:
        return {}
    try:
        parsed = json.loads(stripped)
    except ValueError as exc:
        raise ConfigurationError(
            "MEMOHUB_OTEL_HEADERS_JSON must be a valid JSON object of header key/value strings."
        ) from exc
    if not isinstance(parsed, dict):
        raise ConfigurationError("MEMOHUB_OTEL_HEADERS_JSON must be a JSON object.")
    headers: dict[str, str] = {}
    for k, v in parsed.items():
        if not isinstance(k, str) or not isinstance(v, str) or not k.strip():
            raise ConfigurationError("MEMOHUB_OTEL_HEADERS_JSON entries must be string pairs.")
        headers[k.strip()] = v.strip()
    return headers


class TracerBackend(ABC):
    """Abstract tracer backend for zero-overhead opt-in OTLP/Langfuse span emission."""

    @property
    @abstractmethod
    def enabled(self) -> bool:
        """Return True when span emission is enabled."""

    @abstractmethod
    async def emit_span(
        self,
        name: str,
        *,
        start_time_ns: int,
        end_time_ns: int,
        attributes: dict[str, Any] | None = None,
        error: bool = False,
    ) -> None:
        """Emit a single completed span with whitelisted zero-PII attributes."""

    @asynccontextmanager
    async def span(
        self,
        name: str,
        attributes: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Time an operation and emit a whitelisted span on exit (zero overhead when disabled)."""
        if not self.enabled:
            yield {}
            return
        span_attrs: dict[str, Any] = dict(attributes) if attributes else {}
        span_attrs.setdefault("operation", name)
        start_ns = time.time_ns()
        t0 = time.perf_counter()
        failed = False
        try:
            yield span_attrs
        except Exception:
            failed = True
            span_attrs["status"] = "error"
            raise
        finally:
            if not failed:
                span_attrs.setdefault("status", "ok")
            span_attrs.setdefault("latency_ms", round((time.perf_counter() - t0) * 1000.0, 2))
            end_ns = time.time_ns()
            await self.emit_span(
                name,
                start_time_ns=start_ns,
                end_time_ns=end_ns,
                attributes=span_attrs,
                error=failed,
            )

    async def aclose(self) -> None:
        """Release any underlying HTTP client cleanly."""
        return None


class NoopTracer(TracerBackend):
    """Zero-overhead default tracer when MEMOHUB_ENABLE_OTEL=false."""

    @property
    def enabled(self) -> bool:
        return False

    async def emit_span(
        self,
        name: str,
        *,
        start_time_ns: int,
        end_time_ns: int,
        attributes: dict[str, Any] | None = None,
        error: bool = False,
    ) -> None:
        del name, start_time_ns, end_time_ns, attributes, error
        return None


class OtlpHttpTracer(TracerBackend):
    """Fail-open OTLP/HTTP JSON tracer compatible with OpenTelemetry Collector & Langfuse."""

    def __init__(
        self,
        *,
        endpoint: str,
        service_name: str = "memohub",
        headers: dict[str, str] | None = None,
        timeout_s: float = 3.0,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._url = _validate_otlp_endpoint(endpoint)
        self._service_name = service_name.strip() or "memohub"
        self._headers = dict(headers) if headers else {}
        timeout_val = float(timeout_s)
        if not math.isfinite(timeout_val) or timeout_val <= 0:
            raise ConfigurationError("MEMOHUB_OTEL_TIMEOUT_S must be a positive finite number.")
        self._timeout_s = timeout_val
        self._external_client = http_client
        self._owned_client: httpx.AsyncClient | None = None
        self._transport = transport

    @property
    def enabled(self) -> bool:
        return True

    @property
    def url(self) -> str:
        return self._url

    def _redact(self, text: str) -> str:
        out = text
        for val in self._headers.values():
            if val and val in out:
                out = out.replace(val, "[REDACTED]")
        return out

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None or self._owned_client.is_closed:
            self._owned_client = _create_async_client(
                self._url,
                timeout=self._timeout_s,
                transport=self._transport,
            )
        return self._owned_client

    async def aclose(self) -> None:
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
            self._owned_client = None

    def build_otlp_payload(
        self,
        name: str,
        *,
        start_time_ns: int,
        end_time_ns: int,
        attributes: dict[str, Any] | None = None,
        error: bool = False,
    ) -> dict[str, Any]:
        safe_attrs = sanitize_span_attributes(attributes)
        trace_id = os.urandom(16).hex()
        span_id = os.urandom(8).hex()
        span_obj: dict[str, Any] = {
            "traceId": trace_id,
            "spanId": span_id,
            "name": name,
            "kind": 1,
            "startTimeUnixNano": str(int(start_time_ns)),
            "endTimeUnixNano": str(int(max(end_time_ns, start_time_ns))),
            "attributes": _to_otlp_attributes(safe_attrs),
            "status": {"code": 2 if error else 1},
        }
        return {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {
                                "key": "service.name",
                                "value": {"stringValue": self._service_name},
                            }
                        ]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "memohub.core"},
                            "spans": [span_obj],
                        }
                    ],
                }
            ]
        }

    async def emit_span(
        self,
        name: str,
        *,
        start_time_ns: int,
        end_time_ns: int,
        attributes: dict[str, Any] | None = None,
        error: bool = False,
    ) -> None:
        payload = self.build_otlp_payload(
            name,
            start_time_ns=start_time_ns,
            end_time_ns=end_time_ns,
            attributes=attributes,
            error=error,
        )
        req_headers = {"Content-Type": "application/json", **self._headers}
        try:
            client = self._get_client()
            resp = await client.post(self._url, headers=req_headers, json=payload)
            if resp.status_code >= 400:
                logger.warning(
                    "OTLP trace export returned HTTP %s (fail-open)",
                    resp.status_code,
                )
        except Exception as exc:
            logger.warning(
                "OTLP trace export failed (fail-open): %s",
                self._redact(str(exc) or type(exc).__name__),
            )


def build_tracer(
    cfg: Settings,
    *,
    http_client: httpx.AsyncClient | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> TracerBackend:
    """Build NoopTracer when disabled, or validated OtlpHttpTracer when enabled."""
    if not cfg.enable_otel:
        return NoopTracer()
    headers = _parse_otlp_headers(cfg.otel_headers_json)
    return OtlpHttpTracer(
        endpoint=cfg.otel_exporter_otlp_endpoint,
        service_name=cfg.otel_service_name,
        headers=headers,
        timeout_s=cfg.otel_timeout_s,
        http_client=http_client,
        transport=transport,
    )

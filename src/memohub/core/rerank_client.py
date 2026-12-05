"""Optional fail-fast cloud Rerank client (SiliconFlow / Jina / Cohere compatible /rerank)."""

from __future__ import annotations

import ipaddress
import math
import os
from typing import Any
from urllib.parse import urlsplit

import httpx

from memohub.config import Settings
from memohub.core.quota_cost import emit_captured_usage, extract_rerank_usage
from memohub.exceptions import ConfigurationError

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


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


def _create_async_client(
    url: str,
    *,
    timeout: float,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Build an httpx.AsyncClient resilient to loopback proxies and CIDR NO_PROXY entries."""
    if transport is not None:
        return httpx.AsyncClient(timeout=timeout, transport=transport, trust_env=False)
    if _is_loopback_url(url):
        return httpx.AsyncClient(timeout=timeout, trust_env=False)
    try:
        return httpx.AsyncClient(timeout=timeout, trust_env=True)
    except httpx.InvalidURL:
        # Windows proxy tools often set CIDR entries like `::1/128` in NO_PROXY which httpx rejects.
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


def _validate_rerank_base_url(raw_url: str) -> str:
    stripped = raw_url.strip()
    if not stripped:
        raise ConfigurationError(
            "MEMOHUB_RERANK_BASE_URL must be a valid http(s) URL without userinfo "
            "when Rerank is enabled."
        )
    try:
        parts = urlsplit(stripped)
        _ = parts.port
    except ValueError:
        raise ConfigurationError(
            "MEMOHUB_RERANK_BASE_URL must be a valid http(s) URL without userinfo "
            "when Rerank is enabled."
        ) from None
    if (
        parts.scheme.lower() not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or bool(parts.query)
        or bool(parts.fragment)
    ):
        raise ConfigurationError(
            "MEMOHUB_RERANK_BASE_URL must be a valid http(s) URL without userinfo "
            "when Rerank is enabled."
        )
    return stripped.rstrip("/")


class RerankClient:
    """Async cloud Rerank client with fail-fast config validation and secret redaction."""

    def __init__(
        self,
        cfg: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cfg = cfg
        self._transport = transport

    @property
    def model_name(self) -> str:
        """Configured cloud rerank model identifier."""
        return self.cfg.rerank_model.strip()

    def validate_config(self) -> tuple[str, str, str]:
        """Validate rerank credentials, model, base URL, and timeout; raise ConfigurationError."""
        api_key = self.cfg.rerank_api_key.strip()
        if not api_key:
            raise ConfigurationError(
                "MEMOHUB_RERANK_API_KEY is required when Rerank is enabled "
                "(never falls back to MEMOHUB_LLM_API_KEY or MEMOHUB_EMBEDDING_API_KEY)."
            )
        model = self.cfg.rerank_model.strip()
        if not model:
            raise ConfigurationError("MEMOHUB_RERANK_MODEL is required when Rerank is enabled.")
        base_url = _validate_rerank_base_url(self.cfg.rerank_base_url)
        timeout_s = float(self.cfg.rerank_timeout_s)
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ConfigurationError("MEMOHUB_RERANK_TIMEOUT_S must be a positive finite number.")
        return base_url, api_key, model

    @staticmethod
    def _redact(text: str, api_key: str) -> str:
        if api_key and api_key in text:
            return text.replace(api_key, "[REDACTED]")
        return text

    async def rerank(
        self,
        query: str,
        documents: list[str],
        *,
        top_n: int | None = None,
    ) -> list[tuple[int, float]]:
        """Score and sort documents via POST {rerank_base_url}/rerank.

        Returns a list of ``(original_index, score)`` tuples sorted descending by
        ``(score, -index)``, deduplicated by index (keeping highest score) and filtered
        to valid indices ``0 <= index < len(documents)``.

        Raises:
            ConfigurationError: When required Rerank settings are missing or invalid.
            RuntimeError: On HTTP status errors, timeouts, transport failures, or malformed
                responses (sanitized so ``rerank_api_key`` is never leaked).
        """
        base_url, api_key, model = self.validate_config()
        if not documents:
            return []
        if top_n is not None and top_n <= 0:
            return []

        effective_top_n = len(documents) if top_n is None else min(int(top_n), len(documents))
        url = f"{base_url}/rerank"
        payload: dict[str, Any] = {
            "model": model,
            "query": query,
            "documents": documents,
            "top_n": effective_top_n,
        }

        try:
            async with _create_async_client(
                url,
                timeout=float(self.cfg.rerank_timeout_s),
                transport=self._transport,
            ) as client:
                resp = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    json=payload,
                )
                resp.raise_for_status()
                body = resp.json()
        except httpx.HTTPStatusError as exc:
            detail = self._redact(
                f"HTTP {exc.response.status_code}: {exc.response.text[:300]}",
                api_key,
            )
            raise RuntimeError(f"Rerank request failed ({detail})") from None
        except httpx.TimeoutException as exc:
            detail = self._redact(str(exc), api_key)
            raise RuntimeError(f"Rerank request timed out: {detail}") from None
        except httpx.HTTPError as exc:
            detail = self._redact(str(exc), api_key)
            raise RuntimeError(f"Rerank transport error: {detail}") from None
        except ValueError as exc:
            detail = self._redact(str(exc), api_key)
            raise RuntimeError(f"Rerank returned non-JSON HTTP body: {detail}") from None

        if not isinstance(body, dict):
            raise RuntimeError("Invalid /rerank response: expected a JSON object.")
        raw_results = body.get("results")
        if not isinstance(raw_results, list):
            raise RuntimeError("Invalid /rerank response: missing 'results' list.")

        doc_count = len(documents)
        best_by_index: dict[int, float] = {}
        for entry in raw_results:
            if not isinstance(entry, dict):
                raise RuntimeError("Invalid /rerank response: each result entry must be an object.")
            raw_idx = entry.get("index")
            if isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
                continue
            if raw_idx < 0 or raw_idx >= doc_count:
                continue

            raw_score = entry.get("relevance_score")
            if raw_score is None:
                raw_score = entry.get("score")
            if raw_score is None or isinstance(raw_score, bool):
                continue
            try:
                score = float(raw_score)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(score):
                continue

            prev = best_by_index.get(raw_idx)
            if prev is None or score > prev:
                best_by_index[raw_idx] = score

        ranked = sorted(
            best_by_index.items(),
            key=lambda pair: (pair[1], -pair[0]),
            reverse=True,
        )
        parsed_usage = extract_rerank_usage(body)
        if parsed_usage is not None:
            prompt_tokens, completion_tokens, total_tokens = parsed_usage
            raw_model = body.get("model")
            reported_model = (
                raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else model
            )
            emit_captured_usage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                model=reported_model,
                estimated=False,
            )
        return ranked[:effective_top_n]

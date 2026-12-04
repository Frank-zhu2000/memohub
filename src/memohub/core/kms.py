"""Envelope encryption KMS providers (Local AES-256-GCM master key & pluggable HTTP KMS)."""

from __future__ import annotations

import base64
import binascii
import math
import os
import re
import uuid
from abc import ABC, abstractmethod
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from memohub.config import Settings
from memohub.core.rerank_client import _create_async_client
from memohub.exceptions import ArchiveIntegrityError, ConfigurationError, CryptoShreddedError
from memohub.models import SubjectKeyRecord, SubjectKeyStatus, compute_subject_key_hash

DEK_BYTES = 32
GCM_NONCE_BYTES = 12
_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def generate_dek() -> bytes:
    """Generate a fresh cryptographically random 256-bit subject DEK."""
    return os.urandom(DEK_BYTES)


def build_dek_aad(tenant_id: str, subject_id_hash: str, key_id: str) -> bytes:
    """Build domain-separated AAD binding a wrapped DEK to tenant, subject hash, and key_id."""
    return f"memohub-dek:{tenant_id}:{subject_id_hash}:{key_id}".encode()


def parse_master_key(raw: str) -> bytes:
    """Parse a 32-byte AES-256 master key from 64-char hex or (urlsafe) base64.

    Never echoes the raw secret key in raised ConfigurationError messages.
    """
    if not isinstance(raw, str):
        raise ConfigurationError(
            "MEMOHUB_KMS_MASTER_KEY must be a 32-byte key encoded as 64-char hex or base64."
        )
    cleaned = raw.strip()
    if not cleaned:
        raise ConfigurationError(
            "MEMOHUB_KMS_MASTER_KEY is required when kms_provider='local' and archive is enabled."
        )
    if _HEX_64_RE.fullmatch(cleaned):
        return bytes.fromhex(cleaned)

    padded = cleaned + ("=" * ((4 - len(cleaned) % 4) % 4))
    for decoder in (
        lambda s: base64.b64decode(s, validate=True),
        lambda s: base64.urlsafe_b64decode(s),
    ):
        try:
            decoded = decoder(padded)
        except (binascii.Error, ValueError):
            continue
        if len(decoded) == DEK_BYTES:
            return decoded

    raise ConfigurationError(
        "MEMOHUB_KMS_MASTER_KEY must decode to exactly 32 bytes (64-char hex or base64)."
    )


def _validate_kms_http_url(raw_url: str) -> str:
    stripped = raw_url.strip()
    if not stripped:
        raise ConfigurationError(
            "MEMOHUB_KMS_HTTP_URL is required when kms_provider='http' and archive is enabled."
        )
    try:
        parts = urlsplit(stripped)
        _ = parts.port
    except ValueError:
        raise ConfigurationError(
            "MEMOHUB_KMS_HTTP_URL must be a valid https:// (or loopback http://) URL."
        ) from None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if (
        scheme not in {"http", "https"}
        or not host
        or parts.username is not None
        or parts.password is not None
        or bool(parts.query)
        or bool(parts.fragment)
    ):
        raise ConfigurationError(
            "MEMOHUB_KMS_HTTP_URL must be a valid https:// (or loopback http://) URL "
            "without userinfo, query, or fragment."
        )
    if scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise ConfigurationError(
            "MEMOHUB_KMS_HTTP_URL must use https:// for non-loopback hosts."
        )
    return stripped.rstrip("/")


def _assert_record_active_and_bound(
    record: SubjectKeyRecord,
    *,
    expected_tenant_id: str | None = None,
    expected_subject_id_hash: str | None = None,
) -> None:
    if record.status == SubjectKeyStatus.DESTROYED or not record.wrapped_dek.strip():
        raise CryptoShreddedError(
            f"Subject key {record.id!r} has been destroyed and cannot unwrap archived content."
        )
    if expected_tenant_id is not None and record.tenant_id != expected_tenant_id:
        raise ArchiveIntegrityError("Cross-tenant subject DEK unwrap denied.")
    if (
        expected_subject_id_hash is not None
        and record.subject_id_hash != expected_subject_id_hash
    ):
        raise ArchiveIntegrityError("Cross-subject DEK unwrap denied.")


class KmsProvider(ABC):
    """Abstract envelope KMS provider wrapping/unwrapping per-subject 256-bit DEKs."""

    @property
    @abstractmethod
    def provider_name(self) -> Literal["local", "http", "disabled"]:
        """Identifier recorded on SubjectKeyRecord.kms_provider."""

    @property
    @abstractmethod
    def kek_id(self) -> str:
        """Identifier of the Key Encryption Key used to wrap DEKs."""

    @abstractmethod
    async def wrap_dek(
        self,
        dek: bytes,
        *,
        tenant_id: str,
        subject_id_hash: str,
        key_id: str,
    ) -> tuple[str, str]:
        """Wrap a 32-byte DEK bound to AAD and return (wrapped_dek_b64, dek_nonce_b64)."""

    @abstractmethod
    async def unwrap_dek(
        self,
        record: SubjectKeyRecord,
        *,
        expected_tenant_id: str | None = None,
        expected_subject_id_hash: str | None = None,
    ) -> bytes:
        """Unwrap a stored SubjectKeyRecord back into its 32-byte plaintext DEK."""

    async def create_wrapped_subject_key(
        self,
        *,
        tenant_id: str,
        subject_id: str,
        key_id: str | None = None,
        key_version: int = 1,
    ) -> tuple[SubjectKeyRecord, bytes]:
        """Generate a new 256-bit DEK, wrap it under this provider, and return (record, dek)."""
        if self.provider_name not in {"local", "http"}:
            raise ConfigurationError(
                "Cold archive KMS is disabled or unconfigured; enable archive and set KMS settings."
            )
        dek = generate_dek()
        subject_hash = compute_subject_key_hash(tenant_id, subject_id)
        resolved_key_id = key_id or f"skey_{uuid.uuid4().hex[:16]}"
        wrapped_dek, dek_nonce = await self.wrap_dek(
            dek,
            tenant_id=tenant_id,
            subject_id_hash=subject_hash,
            key_id=resolved_key_id,
        )
        record = SubjectKeyRecord(
            id=resolved_key_id,
            tenant_id=tenant_id,
            subject_id_hash=subject_hash,
            key_version=key_version,
            kms_provider=self.provider_name,
            kek_id=self.kek_id,
            wrapped_dek=wrapped_dek,
            dek_nonce=dek_nonce,
            status=SubjectKeyStatus.ACTIVE,
        )
        return record, dek

    async def aclose(self) -> None:
        """Release any underlying HTTP/network resources."""
        return None


class DisabledKmsProvider(KmsProvider):
    """No-op placeholder when archive is disabled and no KMS credentials are configured."""

    def __init__(self, *, kek_id: str = "master-v1") -> None:
        self._kek_id = kek_id.strip() or "master-v1"

    @property
    def provider_name(self) -> Literal["local", "http", "disabled"]:
        return "disabled"

    @property
    def kek_id(self) -> str:
        return self._kek_id

    async def wrap_dek(
        self,
        dek: bytes,
        *,
        tenant_id: str,
        subject_id_hash: str,
        key_id: str,
    ) -> tuple[str, str]:
        del dek, tenant_id, subject_id_hash, key_id
        raise ConfigurationError(
            "KMS is not configured. Set MEMOHUB_ENABLE_ARCHIVE=true and configure "
            "MEMOHUB_KMS_MASTER_KEY (local) or MEMOHUB_KMS_HTTP_URL + MEMOHUB_KMS_HTTP_TOKEN."
        )

    async def unwrap_dek(
        self,
        record: SubjectKeyRecord,
        *,
        expected_tenant_id: str | None = None,
        expected_subject_id_hash: str | None = None,
    ) -> bytes:
        _assert_record_active_and_bound(
            record,
            expected_tenant_id=expected_tenant_id,
            expected_subject_id_hash=expected_subject_id_hash,
        )
        raise ConfigurationError(
            "KMS is not configured to unwrap archived subject keys."
        )


class LocalMasterKeyProvider(KmsProvider):
    """Local AES-256-GCM master-key KmsProvider binding tenant/subject/key AAD."""

    def __init__(self, master_key: str | bytes, *, kek_id: str = "master-v1") -> None:
        if isinstance(master_key, bytes):
            if len(master_key) != DEK_BYTES:
                raise ConfigurationError(
                    "LocalMasterKeyProvider requires a 32-byte AES-256 master key."
                )
            key_bytes = master_key
        else:
            key_bytes = parse_master_key(master_key)
        self._kek_id = kek_id.strip() or "master-v1"
        self._aesgcm = AESGCM(key_bytes)

    @property
    def provider_name(self) -> Literal["local", "http", "disabled"]:
        return "local"

    @property
    def kek_id(self) -> str:
        return self._kek_id

    async def wrap_dek(
        self,
        dek: bytes,
        *,
        tenant_id: str,
        subject_id_hash: str,
        key_id: str,
    ) -> tuple[str, str]:
        if not isinstance(dek, (bytes, bytearray)) or len(dek) != DEK_BYTES:
            raise ValueError(f"DEK must be exactly {DEK_BYTES} bytes")
        nonce = os.urandom(GCM_NONCE_BYTES)
        aad = build_dek_aad(tenant_id, subject_id_hash, key_id)
        ct = self._aesgcm.encrypt(nonce, bytes(dek), aad)
        return (
            base64.b64encode(ct).decode("ascii"),
            base64.b64encode(nonce).decode("ascii"),
        )

    async def unwrap_dek(
        self,
        record: SubjectKeyRecord,
        *,
        expected_tenant_id: str | None = None,
        expected_subject_id_hash: str | None = None,
    ) -> bytes:
        _assert_record_active_and_bound(
            record,
            expected_tenant_id=expected_tenant_id,
            expected_subject_id_hash=expected_subject_id_hash,
        )
        if not record.dek_nonce.strip():
            raise ArchiveIntegrityError(
                f"Subject key {record.id!r} is missing required AES-GCM nonce."
            )
        try:
            wrapped_bytes = base64.b64decode(record.wrapped_dek, validate=True)
            nonce_bytes = base64.b64decode(record.dek_nonce, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ArchiveIntegrityError(
                "Corrupted base64 encoding on wrapped subject DEK."
            ) from exc
        if len(nonce_bytes) != GCM_NONCE_BYTES:
            raise ArchiveIntegrityError("Invalid AES-GCM nonce length on wrapped subject DEK.")

        aad = build_dek_aad(record.tenant_id, record.subject_id_hash, record.id)
        try:
            dek = self._aesgcm.decrypt(nonce_bytes, wrapped_bytes, aad)
        except (InvalidTag, ValueError) as exc:
            raise ArchiveIntegrityError(
                "Subject DEK unwrap failed: master key, ciphertext, or AAD mismatch."
            ) from exc
        if len(dek) != DEK_BYTES:
            raise ArchiveIntegrityError("Unwrapped DEK has unexpected byte length.")
        return dek


class HttpKmsProvider(KmsProvider):
    """Pluggable HTTPS / loopback HTTP remote KMS provider with Bearer auth."""

    def __init__(
        self,
        url: str,
        *,
        token: str,
        kek_id: str = "master-v1",
        timeout_s: float = 10.0,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = _validate_kms_http_url(url)
        cleaned_token = token.strip()
        if not cleaned_token:
            raise ConfigurationError(
                "MEMOHUB_KMS_HTTP_TOKEN is required when kms_provider='http'."
            )
        timeout_val = float(timeout_s)
        if not math.isfinite(timeout_val) or timeout_val <= 0:
            raise ConfigurationError("MEMOHUB_KMS_TIMEOUT_S must be a positive finite number.")
        self._token = cleaned_token
        self._kek_id = kek_id.strip() or "master-v1"
        self._timeout_s = timeout_val
        self._external_client = http_client
        self._owned_client: httpx.AsyncClient | None = None
        self._transport = transport

    @property
    def provider_name(self) -> Literal["local", "http", "disabled"]:
        return "http"

    @property
    def kek_id(self) -> str:
        return self._kek_id

    def _redact(self, message: str) -> str:
        if self._token and self._token in message:
            return message.replace(self._token, "[REDACTED]")
        return message

    def _get_client(self, target_url: str) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None or self._owned_client.is_closed:
            self._owned_client = _create_async_client(
                target_url,
                timeout=self._timeout_s,
                transport=self._transport,
            )
        return self._owned_client

    async def aclose(self) -> None:
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
            self._owned_client = None

    async def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base_url}/{path.lstrip('/')}"
        client = self._get_client(url)
        try:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {self._token}"},
                json=payload,
            )
            resp.raise_for_status()
            body = resp.json()
        except httpx.HTTPStatusError as exc:
            detail = self._redact(
                f"HTTP {exc.response.status_code}: {exc.response.text[:240]}"
            )
            raise ArchiveIntegrityError(f"HTTP KMS /{path} rejected request ({detail})") from None
        except httpx.HTTPError as exc:
            detail = self._redact(str(exc))
            raise ArchiveIntegrityError(f"HTTP KMS /{path} transport error: {detail}") from None
        except ValueError as exc:
            detail = self._redact(str(exc))
            raise ArchiveIntegrityError(
                f"HTTP KMS /{path} returned invalid JSON: {detail}"
            ) from None
        if not isinstance(body, dict):
            raise ArchiveIntegrityError(f"HTTP KMS /{path} response must be a JSON object.")
        return body

    async def wrap_dek(
        self,
        dek: bytes,
        *,
        tenant_id: str,
        subject_id_hash: str,
        key_id: str,
    ) -> tuple[str, str]:
        if not isinstance(dek, (bytes, bytearray)) or len(dek) != DEK_BYTES:
            raise ValueError(f"DEK must be exactly {DEK_BYTES} bytes")
        aad_b64 = base64.b64encode(
            build_dek_aad(tenant_id, subject_id_hash, key_id)
        ).decode("ascii")
        body = await self._post_json(
            "wrap",
            {
                "kek_id": self._kek_id,
                "key_id": key_id,
                "tenant_id": tenant_id,
                "subject_id_hash": subject_id_hash,
                "aad_b64": aad_b64,
                "plaintext_dek_b64": base64.b64encode(bytes(dek)).decode("ascii"),
            },
        )
        wrapped = body.get("wrapped_dek")
        nonce = body.get("dek_nonce", "")
        if not isinstance(wrapped, str) or not wrapped.strip():
            raise ArchiveIntegrityError("HTTP KMS /wrap response missing non-empty 'wrapped_dek'.")
        if not isinstance(nonce, str):
            raise ArchiveIntegrityError("HTTP KMS /wrap response 'dek_nonce' must be a string.")
        return wrapped.strip(), nonce.strip()

    async def unwrap_dek(
        self,
        record: SubjectKeyRecord,
        *,
        expected_tenant_id: str | None = None,
        expected_subject_id_hash: str | None = None,
    ) -> bytes:
        _assert_record_active_and_bound(
            record,
            expected_tenant_id=expected_tenant_id,
            expected_subject_id_hash=expected_subject_id_hash,
        )
        aad_b64 = base64.b64encode(
            build_dek_aad(record.tenant_id, record.subject_id_hash, record.id)
        ).decode("ascii")
        body = await self._post_json(
            "unwrap",
            {
                "kek_id": record.kek_id,
                "key_id": record.id,
                "tenant_id": record.tenant_id,
                "subject_id_hash": record.subject_id_hash,
                "aad_b64": aad_b64,
                "wrapped_dek": record.wrapped_dek,
                "dek_nonce": record.dek_nonce,
            },
        )
        raw_plain = body.get("plaintext_dek_b64")
        if not isinstance(raw_plain, str) or not raw_plain.strip():
            raise ArchiveIntegrityError(
                "HTTP KMS /unwrap response missing 'plaintext_dek_b64'."
            )
        try:
            dek = base64.b64decode(raw_plain.strip(), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ArchiveIntegrityError(
                "HTTP KMS /unwrap returned invalid base64 DEK."
            ) from exc
        if len(dek) != DEK_BYTES:
            raise ArchiveIntegrityError(
                "HTTP KMS /unwrap returned DEK with unexpected length."
            )
        return dek


def build_kms_provider(
    cfg: Settings,
    *,
    http_client: httpx.AsyncClient | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> KmsProvider:
    """Build configured KmsProvider; fails fast with ConfigurationError when archive is enabled."""
    provider = cfg.kms_provider
    if not cfg.enable_archive:
        if provider == "local" and cfg.kms_master_key.strip():
            return LocalMasterKeyProvider(cfg.kms_master_key, kek_id=cfg.kms_key_id)
        if provider == "http" and cfg.kms_http_url.strip() and cfg.kms_http_token.strip():
            return HttpKmsProvider(
                cfg.kms_http_url,
                token=cfg.kms_http_token,
                kek_id=cfg.kms_key_id,
                timeout_s=cfg.kms_timeout_s,
                http_client=http_client,
                transport=transport,
            )
        return DisabledKmsProvider(kek_id=cfg.kms_key_id)

    if provider == "local":
        return LocalMasterKeyProvider(cfg.kms_master_key, kek_id=cfg.kms_key_id)
    if provider == "http":
        return HttpKmsProvider(
            cfg.kms_http_url,
            token=cfg.kms_http_token,
            kek_id=cfg.kms_key_id,
            timeout_s=cfg.kms_timeout_s,
            http_client=http_client,
            transport=transport,
        )
    raise ConfigurationError(f"Unsupported MEMOHUB_KMS_PROVIDER: {provider!r}")

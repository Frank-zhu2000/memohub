"""Zero-boto3 async S3/MinIO/COS cold archive client (AWS SigV4) and AES-256-GCM payload codec."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import math
import os
import re
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from urllib.parse import quote, urlsplit

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from memohub.config import Settings
from memohub.core.kms import DEK_BYTES, GCM_NONCE_BYTES
from memohub.core.rerank_client import _create_async_client
from memohub.exceptions import ArchiveIntegrityError, ConfigurationError

ARCHIVE_CIPHERTEXT_MAGIC = b"MHA1"
_GCM_TAG_BYTES = 16
_MIN_CIPHERTEXT_BYTES = len(ARCHIVE_CIPHERTEXT_MAGIC) + GCM_NONCE_BYTES + _GCM_TAG_BYTES
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_INTERNAL_SUFFIXES = (".local", ".internal", ".localhost", ".svc", ".svc.cluster.local")
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")


def build_archive_aad(
    tenant_id: str, space_id: str, source_id: str, subject_id_hash: str
) -> bytes:
    """Build domain-separated AAD binding archived L0 ciphertext to tenant/space/source/subject."""
    return (
        f"memohub-l0:{tenant_id}:{space_id}:{source_id}:{subject_id_hash}".encode()
    )


def build_archive_object_key(
    prefix: str,
    *,
    tenant_id: str,
    space_id: str,
    subject_id_hash: str,
    source_id: str,
) -> str:
    """Build a safe, zero-plaintext-PII S3 object key for an encrypted L0 source blob."""
    clean_prefix = "/".join(
        quote(seg, safe="-._~")
        for seg in prefix.replace("\\", "/").split("/")
        if seg and seg not in {".", ".."}
    )
    q_tenant = quote(tenant_id, safe="-._~")
    q_space = quote(space_id, safe="-._~")
    q_subj = quote(subject_id_hash, safe="-._~")
    q_src = quote(source_id, safe="-._~")
    leaf = f"{q_tenant}/{q_space}/{q_subj}/{q_src}.mha1"
    return f"{clean_prefix}/{leaf}" if clean_prefix else leaf


def build_certificate_object_key(
    prefix: str,
    *,
    tenant_id: str,
    request_id: str,
) -> str:
    """Build a safe, zero-plaintext-PII S3 object key for a signed DeletionCertificate JSON."""
    clean_prefix = "/".join(
        quote(seg, safe="-._~")
        for seg in prefix.replace("\\", "/").split("/")
        if seg and seg not in {".", ".."}
    )
    q_tenant = quote(tenant_id, safe="-._~")
    q_req = quote(request_id, safe="-._~")
    leaf = f"certificates/{q_tenant}/{q_req}.json"
    return f"{clean_prefix}/{leaf}" if clean_prefix else leaf


def encrypt_archive_payload(
    dek: bytes,
    plaintext: str,
    *,
    tenant_id: str,
    space_id: str,
    source_id: str,
    subject_id_hash: str,
) -> bytes:
    """Encrypt an L0 source string as b'MHA1' || nonce_12b || AES-256-GCM(plaintext, aad)."""
    if not isinstance(dek, (bytes, bytearray)) or len(dek) != DEK_BYTES:
        raise ValueError(f"DEK must be exactly {DEK_BYTES} bytes")
    plaintext_bytes = plaintext.encode("utf-8")
    nonce = os.urandom(GCM_NONCE_BYTES)
    aad = build_archive_aad(tenant_id, space_id, source_id, subject_id_hash)
    ct = AESGCM(bytes(dek)).encrypt(nonce, plaintext_bytes, aad)
    return ARCHIVE_CIPHERTEXT_MAGIC + nonce + ct


def decrypt_archive_payload(
    dek: bytes,
    ciphertext: bytes,
    *,
    tenant_id: str,
    space_id: str,
    source_id: str,
    subject_id_hash: str,
    expected_ciphertext_sha256: str | None = None,
    expected_plaintext_sha256: str | None = None,
) -> str:
    """Verify MHA1 header, optional SHA-256 digests, and AES-256-GCM tag/AAD, returning UTF-8."""
    if not isinstance(dek, (bytes, bytearray)) or len(dek) != DEK_BYTES:
        raise ArchiveIntegrityError("Invalid DEK byte length during archive decryption.")
    if expected_ciphertext_sha256 is not None:
        actual_ct_sha = hashlib.sha256(ciphertext).hexdigest()
        if not hmac.compare_digest(actual_ct_sha, expected_ciphertext_sha256.strip().lower()):
            raise ArchiveIntegrityError(
                "Cold archive ciphertext SHA-256 digest mismatch."
            )
    if len(ciphertext) < _MIN_CIPHERTEXT_BYTES or ciphertext[:4] != ARCHIVE_CIPHERTEXT_MAGIC:
        raise ArchiveIntegrityError(
            "Invalid cold archive ciphertext header or truncated payload."
        )
    nonce = ciphertext[4 : 4 + GCM_NONCE_BYTES]
    body = ciphertext[4 + GCM_NONCE_BYTES :]
    aad = build_archive_aad(tenant_id, space_id, source_id, subject_id_hash)
    try:
        plaintext_bytes = AESGCM(bytes(dek)).decrypt(nonce, body, aad)
    except (InvalidTag, ValueError) as exc:
        raise ArchiveIntegrityError(
            "Cold archive AES-256-GCM authentication tag or AAD verification failed."
        ) from exc

    if expected_plaintext_sha256 is not None:
        actual_pt_sha = hashlib.sha256(plaintext_bytes).hexdigest()
        if not hmac.compare_digest(actual_pt_sha, expected_plaintext_sha256.strip().lower()):
            raise ArchiveIntegrityError(
                "Cold archive plaintext SHA-256 digest mismatch after decryption."
            )
    try:
        return plaintext_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ArchiveIntegrityError("Decrypted cold archive payload is not valid UTF-8.") from exc


def _is_internal_or_loopback_host(host: str) -> bool:
    lowered = host.lower().strip(".")
    if not lowered:
        return False
    if lowered in _LOOPBACK_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(lowered)
        return bool(ip.is_loopback or ip.is_private or ip.is_link_local)
    except ValueError:
        pass
    # Single-label Docker/Compose service hostnames (e.g. "minio") or cluster-local domains
    if "." not in lowered:
        return True
    return lowered.endswith(_INTERNAL_SUFFIXES)


def _validate_s3_endpoint(raw_endpoint: str) -> str:
    stripped = raw_endpoint.strip()
    if not stripped:
        raise ConfigurationError(
            "MEMOHUB_ARCHIVE_S3_ENDPOINT is required when MEMOHUB_ENABLE_ARCHIVE=true."
        )
    try:
        parts = urlsplit(stripped)
        _ = parts.port
    except ValueError:
        raise ConfigurationError(
            "MEMOHUB_ARCHIVE_S3_ENDPOINT must be a valid http(s) URL without userinfo."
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
            "MEMOHUB_ARCHIVE_S3_ENDPOINT must be a valid http(s) URL without userinfo, "
            "query, or fragment."
        )
    if scheme == "http" and not _is_internal_or_loopback_host(host):
        raise ConfigurationError(
            "MEMOHUB_ARCHIVE_S3_ENDPOINT must use https:// for public endpoints "
            "(http:// is allowed only for loopback, private IP, or internal service hosts)."
        )
    return stripped.rstrip("/")


def _validate_s3_bucket(raw_bucket: str) -> str:
    bucket = raw_bucket.strip()
    if not bucket or not _BUCKET_RE.fullmatch(bucket) or ".." in bucket:
        raise ConfigurationError(
            "MEMOHUB_ARCHIVE_S3_BUCKET must be a valid lowercase S3 bucket name "
            "when MEMOHUB_ENABLE_ARCHIVE=true."
        )
    return bucket


def _hmac_sha256(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _sign_s3_request(
    *,
    method: str,
    endpoint: str,
    bucket: str,
    object_key: str,
    region: str,
    access_key: str,
    secret_key: str,
    path_style: bool,
    payload: bytes = b"",
    content_type: str | None = None,
    now: datetime | None = None,
) -> tuple[str, dict[str, str]]:
    """Sign an S3-compatible HTTP request using AWS Signature Version 4 (AWS4-HMAC-SHA256)."""
    parts = urlsplit(endpoint)
    scheme = parts.scheme.lower()
    hostname = parts.hostname or ""
    port = parts.port
    base_path = parts.path.rstrip("/")
    default_port = 443 if scheme == "https" else 80

    clean_key = object_key.lstrip("/")
    encoded_key = "/".join(quote(seg, safe="-._~") for seg in clean_key.split("/"))

    if path_style:
        host_display = f"[{hostname}]" if ":" in hostname else hostname
        host_header = (
            f"{host_display}:{port}"
            if (port is not None and port != default_port)
            else host_display
        )
        encoded_bucket = quote(bucket, safe="-._~")
        canonical_uri = f"{base_path}/{encoded_bucket}/{encoded_key}"
    else:
        vh_host = f"{bucket}.{hostname}"
        host_header = (
            f"{vh_host}:{port}" if (port is not None and port != default_port) else vh_host
        )
        canonical_uri = f"{base_path}/{encoded_key}"

    if not canonical_uri.startswith("/"):
        canonical_uri = f"/{canonical_uri}"

    url = f"{scheme}://{host_header}{canonical_uri}"

    ts = (now or datetime.now(UTC)).astimezone(UTC)
    amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = ts.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(payload).hexdigest()

    headers_to_sign: dict[str, str] = {
        "host": host_header,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if content_type:
        headers_to_sign["content-type"] = content_type.strip()

    sorted_items = sorted(headers_to_sign.items(), key=lambda kv: kv[0])
    canonical_headers = "".join(f"{k}:{' '.join(v.strip().split())}\n" for k, v in sorted_items)
    signed_headers = ";".join(k for k, _ in sorted_items)

    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            "",
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    k_date = _hmac_sha256(f"AWS4{secret_key}".encode(), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, "s3")
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(
        k_signing, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    authorization = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )

    request_headers: dict[str, str] = {
        "Host": host_header,
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": authorization,
    }
    if content_type:
        request_headers["Content-Type"] = content_type.strip()
    return url, request_headers


class ColdArchiveBackend(ABC):
    """Abstract encrypted blob store for cold-archived L0 MemorySource payloads."""

    @property
    @abstractmethod
    def enabled(self) -> bool:
        """Return True when cold archive persistence is active."""

    @property
    def prefix(self) -> str:
        return "memohub"

    def build_object_key(
        self,
        *,
        tenant_id: str,
        space_id: str,
        subject_id_hash: str,
        source_id: str,
    ) -> str:
        return build_archive_object_key(
            self.prefix,
            tenant_id=tenant_id,
            space_id=space_id,
            subject_id_hash=subject_id_hash,
            source_id=source_id,
        )

    def build_certificate_object_key(
        self,
        *,
        tenant_id: str,
        request_id: str,
    ) -> str:
        return build_certificate_object_key(
            self.prefix,
            tenant_id=tenant_id,
            request_id=request_id,
        )

    def build_archive_uri(self, object_key: str) -> str:
        bucket = getattr(self, "bucket", "") or "memohub"
        return f"s3://{bucket}/{object_key.lstrip('/')}"

    @abstractmethod
    async def put_bytes(
        self,
        object_key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        """Upload ciphertext bytes and return canonical archive URI (s3://bucket/key)."""

    @abstractmethod
    async def get_bytes(self, object_key: str) -> bytes:
        """Download ciphertext bytes for object_key or raise ArchiveIntegrityError."""

    @abstractmethod
    async def head_object(self, object_key: str) -> bool:
        """Return True if object_key exists in object storage, False on 404."""

    @abstractmethod
    async def delete_object(self, object_key: str) -> bool:
        """Idempotently delete object_key; return True if removed, False if already absent."""

    async def delete_objects(self, object_keys: list[str]) -> int:
        """Delete a batch of deduplicated object keys and return count deleted."""
        deleted = 0
        for key in dict.fromkeys(k for k in object_keys if k):
            if await self.delete_object(key):
                deleted += 1
        return deleted

    async def aclose(self) -> None:
        """Release underlying HTTP/network connections cleanly."""
        return None


class NoopArchiveBackend(ColdArchiveBackend):
    """Zero-dependency placeholder backend used when MEMOHUB_ENABLE_ARCHIVE=false."""

    @property
    def enabled(self) -> bool:
        return False

    async def put_bytes(
        self,
        object_key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        del object_key, data, content_type
        raise ConfigurationError(
            "Cold archive is disabled. Set MEMOHUB_ENABLE_ARCHIVE=true and configure S3 settings."
        )

    async def get_bytes(self, object_key: str) -> bytes:
        del object_key
        raise ConfigurationError(
            "Cold archive is disabled. Set MEMOHUB_ENABLE_ARCHIVE=true and configure S3 settings."
        )

    async def head_object(self, object_key: str) -> bool:
        del object_key
        return False

    async def delete_object(self, object_key: str) -> bool:
        del object_key
        return False


class S3CompatibleArchiveBackend(ColdArchiveBackend):
    """Pure async httpx + AWS SigV4 S3/MinIO/COS cold archive client (zero boto3)."""

    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        region: str = "us-east-1",
        prefix: str = "memohub",
        path_style: bool = True,
        timeout_s: float = 30.0,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._endpoint = _validate_s3_endpoint(endpoint)
        self._bucket = _validate_s3_bucket(bucket)
        cleaned_ak = access_key.strip()
        cleaned_sk = secret_key.strip()
        cleaned_region = region.strip()
        if not cleaned_ak:
            raise ConfigurationError(
                "MEMOHUB_ARCHIVE_S3_ACCESS_KEY is required when MEMOHUB_ENABLE_ARCHIVE=true."
            )
        if not cleaned_sk:
            raise ConfigurationError(
                "MEMOHUB_ARCHIVE_S3_SECRET_KEY is required when MEMOHUB_ENABLE_ARCHIVE=true."
            )
        if not cleaned_region:
            raise ConfigurationError(
                "MEMOHUB_ARCHIVE_S3_REGION is required when MEMOHUB_ENABLE_ARCHIVE=true."
            )
        timeout_val = float(timeout_s)
        if not math.isfinite(timeout_val) or timeout_val <= 0:
            raise ConfigurationError(
                "MEMOHUB_ARCHIVE_TIMEOUT_S must be a positive finite number."
            )
        self._access_key = cleaned_ak
        self._secret_key = cleaned_sk
        self._region = cleaned_region
        self._prefix = prefix.strip().strip("/")
        self._path_style = bool(path_style)
        self._timeout_s = timeout_val
        self._external_client = http_client
        self._owned_client: httpx.AsyncClient | None = None
        self._transport = transport

    @property
    def enabled(self) -> bool:
        return True

    @property
    def prefix(self) -> str:
        return self._prefix

    @property
    def bucket(self) -> str:
        return self._bucket

    def build_archive_uri(self, object_key: str) -> str:
        return f"s3://{self._bucket}/{object_key.lstrip('/')}"

    def _redact(self, text: str) -> str:
        out = text
        for secret in (self._secret_key, self._access_key):
            if secret and secret in out:
                out = out.replace(secret, "[REDACTED]")
        return out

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

    async def _send_signed(
        self,
        method: str,
        object_key: str,
        *,
        payload: bytes = b"",
        content_type: str | None = None,
    ) -> httpx.Response:
        clean_key = object_key.lstrip("/")
        if not clean_key:
            raise ValueError("object_key must be non-empty")
        url, headers = _sign_s3_request(
            method=method,
            endpoint=self._endpoint,
            bucket=self._bucket,
            object_key=clean_key,
            region=self._region,
            access_key=self._access_key,
            secret_key=self._secret_key,
            path_style=self._path_style,
            payload=payload,
            content_type=content_type,
        )
        client = self._get_client(url)
        try:
            return await client.request(
                method,
                url,
                headers=headers,
                content=payload if payload else None,
            )
        except httpx.HTTPError as exc:
            detail = self._redact(str(exc))
            raise ArchiveIntegrityError(
                f"S3 {method} transport failure for archive object: {detail}"
            ) from None

    async def put_bytes(
        self,
        object_key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        resp = await self._send_signed(
            "PUT", object_key, payload=data, content_type=content_type
        )
        if resp.status_code not in {200, 201, 204}:
            detail = self._redact(f"HTTP {resp.status_code}: {resp.text[:240]}")
            raise ArchiveIntegrityError(f"S3 PUT failed ({detail})")
        return self.build_archive_uri(object_key)

    async def get_bytes(self, object_key: str) -> bytes:
        resp = await self._send_signed("GET", object_key)
        if resp.status_code == 404:
            raise ArchiveIntegrityError("Archived object not found in object storage (HTTP 404).")
        if resp.status_code != 200:
            detail = self._redact(f"HTTP {resp.status_code}: {resp.text[:240]}")
            raise ArchiveIntegrityError(f"S3 GET failed ({detail})")
        return bytes(resp.content)

    async def head_object(self, object_key: str) -> bool:
        resp = await self._send_signed("HEAD", object_key)
        if resp.status_code == 200:
            return True
        if resp.status_code == 404:
            return False
        detail = self._redact(f"HTTP {resp.status_code}")
        raise ArchiveIntegrityError(f"S3 HEAD failed ({detail})")

    async def delete_object(self, object_key: str) -> bool:
        resp = await self._send_signed("DELETE", object_key)
        if resp.status_code in {200, 204}:
            return True
        if resp.status_code == 404:
            return False
        detail = self._redact(f"HTTP {resp.status_code}: {resp.text[:240]}")
        raise ArchiveIntegrityError(f"S3 DELETE failed ({detail})")


def build_archive_backend(
    cfg: Settings,
    *,
    http_client: httpx.AsyncClient | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ColdArchiveBackend:
    """Build configured ColdArchiveBackend; fails fast with ConfigurationError when enabled."""
    if not cfg.enable_archive:
        return NoopArchiveBackend()
    return S3CompatibleArchiveBackend(
        endpoint=cfg.archive_s3_endpoint,
        bucket=cfg.archive_s3_bucket,
        access_key=cfg.archive_s3_access_key,
        secret_key=cfg.archive_s3_secret_key,
        region=cfg.archive_s3_region,
        prefix=cfg.archive_s3_prefix,
        path_style=cfg.archive_s3_path_style,
        timeout_s=cfg.archive_timeout_s,
        http_client=http_client,
        transport=transport,
    )

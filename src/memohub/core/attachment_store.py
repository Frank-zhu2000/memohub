"""Dual-profile encrypted multimodal attachment blob store (Personal local / Team S3+KMS)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import os
import struct
import uuid
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, unquote, urlsplit

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from memohub.config import Settings
from memohub.core.cold_archive import ColdArchiveBackend, S3CompatibleArchiveBackend
from memohub.core.kms import DEK_BYTES, GCM_NONCE_BYTES, KmsProvider
from memohub.exceptions import (
    ArchiveIntegrityError,
    ConfigurationError,
    CryptoShreddedError,
    InvalidInputError,
)
from memohub.models import (
    RequestContext,
    SubjectKeyRecord,
    SubjectKeyStatus,
    compute_subject_key_hash,
)
from memohub.storage.base import StorageRepository

ATTACHMENT_CIPHERTEXT_MAGIC = b"MHAT"
_CIPHERTEXT_VERSION = 1
_HEADER_PREFIX_FMT = "!4sBH"
_HEADER_PREFIX_BYTES = struct.calcsize(_HEADER_PREFIX_FMT)
_MAX_KEY_ID_BYTES = 128
_GCM_TAG_BYTES = 16
_LOCAL_SCHEME = "local://"
_S3_SCHEME = "s3://"
_MAX_LIST_PAGES = 1000


@dataclass(frozen=True)
class StoredBlobResult:
    """Metadata returned by AttachmentBlobStore.put_blob."""

    storage_backend: Literal["local", "s3"]
    blob_uri: str
    encrypted: bool
    kek_id: str | None
    subject_key_hash: str
    sha256: str
    byte_size: int


def _validate_path_segment(value: str, field_name: str) -> str:
    """Validate a single path/key segment against empty values and traversal characters."""
    if not isinstance(value, str):
        raise InvalidInputError(f"{field_name} must be a non-empty string.")
    cleaned = value.strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or ":" in cleaned
        or any(ord(ch) < 32 for ch in cleaned)
    ):
        raise InvalidInputError(f"Invalid {field_name} for attachment storage: {value!r}")
    return cleaned


def _clean_s3_prefix(prefix: str) -> str:
    return "/".join(
        quote(seg, safe="-._~")
        for seg in prefix.replace("\\", "/").split("/")
        if seg and seg not in {".", ".."}
    )


def build_attachment_aad(
    tenant_id: str,
    subject_key_hash: str,
    attachment_id: str,
    key_id: str,
) -> bytes:
    """Build domain-separated AAD binding attachment ciphertext to tenant/subject/id/key."""
    return f"memohub-att:{tenant_id}:{subject_key_hash}:{attachment_id}:{key_id}".encode()


def build_attachment_subject_prefix(
    prefix: str,
    *,
    tenant_id: str,
    subject_key_hash: str,
) -> str:
    """Build S3 key prefix `{prefix}/attachments/{tenant_id}/{subject_key_hash}/`."""
    clean_prefix = _clean_s3_prefix(prefix)
    q_tenant = quote(_validate_path_segment(tenant_id, "tenant_id"), safe="-._~")
    q_subj = quote(_validate_path_segment(subject_key_hash, "subject_key_hash"), safe="-._~")
    leaf = f"attachments/{q_tenant}/{q_subj}/"
    return f"{clean_prefix}/{leaf}" if clean_prefix else leaf


def build_attachment_object_key(
    prefix: str,
    *,
    tenant_id: str,
    subject_key_hash: str,
    attachment_id: str,
) -> str:
    """Build zero-plaintext-PII S3 key for an encrypted attachment blob."""
    subj_prefix = build_attachment_subject_prefix(
        prefix, tenant_id=tenant_id, subject_key_hash=subject_key_hash
    )
    q_att = quote(_validate_path_segment(attachment_id, "attachment_id"), safe="-._~")
    return f"{subj_prefix}{q_att}.enc"


def encrypt_attachment_bytes(
    dek: bytes,
    data: bytes,
    *,
    tenant_id: str,
    subject_key_hash: str,
    attachment_id: str,
    key_id: str,
) -> bytes:
    """Encrypt attachment bytes as MHAT || ver(1B) || key_id_len(2B) || key_id || nonce || GCM."""
    if not isinstance(dek, (bytes, bytearray)) or len(dek) != DEK_BYTES:
        raise ValueError(f"DEK must be exactly {DEK_BYTES} bytes.")
    key_id_bytes = key_id.strip().encode("utf-8")
    if not key_id_bytes or len(key_id_bytes) > _MAX_KEY_ID_BYTES:
        raise ValueError("Invalid subject key_id length for attachment encryption.")
    nonce = os.urandom(GCM_NONCE_BYTES)
    aad = build_attachment_aad(tenant_id, subject_key_hash, attachment_id, key_id.strip())
    ct = AESGCM(bytes(dek)).encrypt(nonce, bytes(data), aad)
    header = struct.pack(
        _HEADER_PREFIX_FMT, ATTACHMENT_CIPHERTEXT_MAGIC, _CIPHERTEXT_VERSION, len(key_id_bytes)
    )
    return header + key_id_bytes + nonce + ct


def parse_attachment_ciphertext_header(ciphertext: bytes) -> tuple[str, bytes, bytes]:
    """Parse MHAT header into (key_id, nonce, gcm_ciphertext) or raise ArchiveIntegrityError."""
    if len(ciphertext) < _HEADER_PREFIX_BYTES + GCM_NONCE_BYTES + _GCM_TAG_BYTES:
        raise ArchiveIntegrityError("Invalid or truncated encrypted attachment payload.")
    magic, version, key_id_len = struct.unpack(
        _HEADER_PREFIX_FMT, ciphertext[:_HEADER_PREFIX_BYTES]
    )
    if magic != ATTACHMENT_CIPHERTEXT_MAGIC or version != _CIPHERTEXT_VERSION:
        raise ArchiveIntegrityError("Invalid encrypted attachment magic header or version.")
    if key_id_len <= 0 or key_id_len > _MAX_KEY_ID_BYTES:
        raise ArchiveIntegrityError("Invalid subject key_id length in attachment ciphertext.")
    min_len = _HEADER_PREFIX_BYTES + key_id_len + GCM_NONCE_BYTES + _GCM_TAG_BYTES
    if len(ciphertext) < min_len:
        raise ArchiveIntegrityError("Truncated encrypted attachment ciphertext.")
    key_start = _HEADER_PREFIX_BYTES
    key_end = key_start + key_id_len
    try:
        key_id = ciphertext[key_start:key_end].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ArchiveIntegrityError("Corrupted subject key_id encoding in attachment.") from exc
    if not key_id.strip() or any(ord(ch) < 32 for ch in key_id):
        raise ArchiveIntegrityError("Malformed subject key_id in encrypted attachment header.")
    nonce_end = key_end + GCM_NONCE_BYTES
    nonce = ciphertext[key_end:nonce_end]
    body = ciphertext[nonce_end:]
    return key_id, nonce, body


def decrypt_attachment_bytes(
    dek: bytes,
    ciphertext: bytes,
    *,
    tenant_id: str,
    subject_key_hash: str,
    attachment_id: str,
    expected_key_id: str | None = None,
    expected_sha256: str | None = None,
) -> bytes:
    """Verify MHAT header, AES-256-GCM tag/AAD, and optional plaintext SHA-256."""
    if not isinstance(dek, (bytes, bytearray)) or len(dek) != DEK_BYTES:
        raise ArchiveIntegrityError("Invalid DEK byte length during attachment decryption.")
    key_id, nonce, body = parse_attachment_ciphertext_header(ciphertext)
    if expected_key_id is not None and key_id != expected_key_id:
        raise ArchiveIntegrityError("Attachment ciphertext key_id does not match expected key.")
    aad = build_attachment_aad(tenant_id, subject_key_hash, attachment_id, key_id)
    try:
        plaintext = AESGCM(bytes(dek)).decrypt(nonce, body, aad)
    except (InvalidTag, ValueError) as exc:
        raise ArchiveIntegrityError(
            "Attachment AES-256-GCM authentication tag or AAD verification failed."
        ) from exc
    if expected_sha256 is not None:
        actual_sha = hashlib.sha256(plaintext).hexdigest()
        if not hmac.compare_digest(actual_sha, expected_sha256.strip().lower()):
            raise ArchiveIntegrityError(
                "Attachment plaintext SHA-256 digest mismatch after decryption."
            )
    return plaintext


async def get_or_create_subject_dek(
    repo: StorageRepository,
    kms: KmsProvider,
    ctx: RequestContext,
    subject_id: str,
) -> tuple[SubjectKeyRecord, bytes]:
    """Fetch and unwrap the active per-subject DEK, or create and persist a new one."""
    if kms.provider_name == "disabled":
        raise ConfigurationError(
            "KMS provider is disabled; cannot create or unwrap per-subject attachment DEKs."
        )
    subject_hash = compute_subject_key_hash(ctx.tenant_id, subject_id)
    existing = await repo.get_active_subject_key(ctx, subject_id)
    if existing is not None:
        dek = await kms.unwrap_dek(
            existing,
            expected_tenant_id=ctx.tenant_id,
            expected_subject_id_hash=subject_hash,
        )
        return existing, dek
    new_record, dek = await kms.create_wrapped_subject_key(
        tenant_id=ctx.tenant_id,
        subject_id=subject_id,
    )
    stored = await repo.create_subject_key(ctx, new_record)
    return stored, dek


async def decrypt_with_subject_dek(
    repo: StorageRepository,
    kms: KmsProvider,
    ctx: RequestContext,
    *,
    subject_id: str,
    attachment_id: str,
    ciphertext: bytes,
    expected_sha256: str | None = None,
) -> bytes:
    """Decrypt MHAT attachment ciphertext using the subject's persisted DEK in subject_keys."""
    if kms.provider_name == "disabled":
        raise ConfigurationError(
            "KMS provider is disabled; cannot decrypt encrypted attachment blobs."
        )
    key_id, _, _ = parse_attachment_ciphertext_header(ciphertext)
    subject_hash = compute_subject_key_hash(ctx.tenant_id, subject_id)
    key_rec = await repo.get_subject_key_by_id(ctx, key_id)
    if (
        key_rec is None
        or key_rec.status == SubjectKeyStatus.DESTROYED
        or not key_rec.wrapped_dek.strip()
    ):
        raise CryptoShreddedError(
            f"Subject encryption key {key_id!r} is missing or destroyed."
        )
    dek = await kms.unwrap_dek(
        key_rec,
        expected_tenant_id=ctx.tenant_id,
        expected_subject_id_hash=subject_hash,
    )
    return decrypt_attachment_bytes(
        dek,
        ciphertext,
        tenant_id=ctx.tenant_id,
        subject_key_hash=subject_hash,
        attachment_id=attachment_id,
        expected_key_id=key_id,
        expected_sha256=expected_sha256,
    )


def _hmac_sha256(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _sign_s3_list_v2_request(
    *,
    endpoint: str,
    bucket: str,
    prefix: str,
    region: str,
    access_key: str,
    secret_key: str,
    path_style: bool,
    continuation_token: str | None = None,
    now: datetime | None = None,
) -> tuple[str, dict[str, str]]:
    """Sign an S3 ListObjectsV2 GET request with AWS Signature Version 4."""
    parts = urlsplit(endpoint)
    scheme = parts.scheme.lower()
    hostname = parts.hostname or ""
    port = parts.port
    base_path = parts.path.rstrip("/")
    default_port = 443 if scheme == "https" else 80

    if path_style:
        host_display = f"[{hostname}]" if ":" in hostname else hostname
        host_header = (
            f"{host_display}:{port}"
            if (port is not None and port != default_port)
            else host_display
        )
        encoded_bucket = quote(bucket, safe="-._~")
        canonical_uri = f"{base_path}/{encoded_bucket}"
    else:
        vh_host = f"{bucket}.{hostname}"
        host_header = (
            f"{vh_host}:{port}" if (port is not None and port != default_port) else vh_host
        )
        canonical_uri = f"{base_path}/"

    if not canonical_uri.startswith("/"):
        canonical_uri = f"/{canonical_uri}"

    query_params: dict[str, str] = {"list-type": "2", "prefix": prefix}
    if continuation_token:
        query_params["continuation-token"] = continuation_token
    canonical_query = "&".join(
        f"{quote(k, safe='-._~')}={quote(v, safe='-._~')}"
        for k, v in sorted(query_params.items())
    )
    url = f"{scheme}://{host_header}{canonical_uri}?{canonical_query}"

    ts = (now or datetime.now(UTC)).astimezone(UTC)
    amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = ts.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(b"").hexdigest()

    headers_to_sign = {
        "host": host_header,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    sorted_items = sorted(headers_to_sign.items(), key=lambda kv: kv[0])
    canonical_headers = "".join(f"{k}:{' '.join(v.strip().split())}\n" for k, v in sorted_items)
    signed_headers = ";".join(k for k, _ in sorted_items)

    canonical_request = "\n".join(
        [
            "GET",
            canonical_uri,
            canonical_query,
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
    headers = {
        "Host": host_header,
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": authorization,
    }
    return url, headers


def _parse_s3_list_v2_xml(xml_bytes: bytes) -> tuple[list[str], str | None]:
    """Parse ListObjectsV2 XML returning (keys, next_continuation_token)."""
    root = ET.fromstring(xml_bytes)
    keys: list[str] = []
    is_truncated = False
    next_token: str | None = None
    for child in root:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "Contents":
            for sub in child:
                if sub.tag.rsplit("}", 1)[-1] == "Key" and sub.text:
                    keys.append(sub.text)
        elif tag == "IsTruncated" and child.text:
            is_truncated = child.text.strip().lower() == "true"
        elif tag == "NextContinuationToken" and child.text:
            next_token = child.text.strip()
    return keys, (next_token if is_truncated else None)


class AttachmentBlobStore(ABC):
    """Abstract dual-profile attachment binary store (Personal local / Team S3+KMS)."""

    @abstractmethod
    async def put_blob(
        self,
        ctx: RequestContext,
        *,
        attachment_id: str,
        subject_id: str,
        data: bytes,
        media_type: str,
    ) -> StoredBlobResult:
        """Persist attachment bytes and return canonical storage metadata."""

    @abstractmethod
    async def get_blob(
        self,
        ctx: RequestContext,
        *,
        blob_uri: str,
        subject_id: str,
        encrypted: bool,
        expected_sha256: str | None = None,
    ) -> bytes:
        """Fetch, optionally decrypt, and verify attachment bytes."""

    @abstractmethod
    async def delete_blob(self, ctx: RequestContext, *, blob_uri: str) -> bool:
        """Idempotently remove a single attachment blob under tenant scope."""

    @abstractmethod
    async def count_subject_blobs(self, tenant_id: str, subject_id: str) -> int:
        """Count live attachment blobs owned by (tenant_id, subject_id)."""

    @abstractmethod
    async def delete_subject_blobs(self, tenant_id: str, subject_id: str) -> int:
        """Delete all attachment blobs owned by (tenant_id, subject_id) for RTBF."""

    async def blob_exists(self, ctx: RequestContext, *, blob_uri: str) -> bool:
        """Return True if the physical attachment blob still exists under tenant scope."""
        return False

    async def aclose(self) -> None:
        """Release any exclusively owned I/O resources cleanly."""
        return None


class LocalAttachmentBlobStore(AttachmentBlobStore):
    """Personal-mode filesystem blob store with traversal guard, SHA-256 & optional KMS."""

    def __init__(
        self,
        root_dir: str | Path,
        *,
        repo: StorageRepository | None = None,
        kms: KmsProvider | None = None,
    ) -> None:
        raw_root = str(root_dir).strip()
        if not raw_root:
            raise ConfigurationError("MEMOHUB_ATTACHMENT_DIR must be a non-empty path.")
        self._root = Path(raw_root)
        self._repo = repo
        self._kms = kms if (kms is not None and kms.provider_name != "disabled") else None
        if self._kms is not None and self._repo is None:
            raise ConfigurationError(
                "LocalAttachmentBlobStore requires a StorageRepository when KMS is enabled."
            )

    @property
    def root_dir(self) -> Path:
        return self._root

    @property
    def encryption_enabled(self) -> bool:
        return self._kms is not None

    def _resolved_root(self) -> Path:
        return self._root.resolve()

    def _ensure_within_root(self, candidate: Path) -> Path:
        root_resolved = self._resolved_root()
        target_resolved = candidate.resolve()
        if target_resolved == root_resolved or not target_resolved.is_relative_to(root_resolved):
            raise InvalidInputError("Attachment blob path escapes configured attachment root.")
        return target_resolved

    def _resolve_blob_uri(self, blob_uri: str) -> tuple[Path, tuple[str, str, str]]:
        if not isinstance(blob_uri, str) or not blob_uri.strip():
            raise InvalidInputError("Attachment blob_uri must be a non-empty string.")
        raw = blob_uri.strip()
        if "\x00" in raw:
            raise InvalidInputError("Attachment blob_uri contains illegal null byte.")
        if raw.startswith(_LOCAL_SCHEME):
            rel_str = raw[len(_LOCAL_SCHEME) :]
        elif "://" in raw:
            raise InvalidInputError(f"Unsupported local attachment blob_uri scheme: {blob_uri!r}")
        else:
            rel_str = raw

        if "\\" in rel_str or rel_str.startswith("/") or ":" in rel_str:
            raise InvalidInputError(f"Invalid or unsafe local attachment blob_uri: {blob_uri!r}")
        parts = [seg for seg in rel_str.split("/") if seg != ""]
        if len(parts) != 3:
            raise InvalidInputError(f"Invalid local attachment blob_uri structure: {blob_uri!r}")
        tenant_seg = _validate_path_segment(parts[0], "tenant_id")
        subj_seg = _validate_path_segment(parts[1], "subject_key_hash")
        file_seg = _validate_path_segment(parts[2], "filename")
        if not (file_seg.endswith(".bin") or file_seg.endswith(".enc")):
            raise InvalidInputError(f"Unsupported attachment blob extension: {file_seg!r}")

        candidate = self._root / tenant_seg / subj_seg / file_seg
        resolved = self._ensure_within_root(candidate)
        return resolved, (tenant_seg, subj_seg, file_seg)

    def _subject_dir(self, tenant_id: str, subject_id: str) -> Path:
        tenant_seg = _validate_path_segment(tenant_id, "tenant_id")
        subj_hash = compute_subject_key_hash(tenant_seg, subject_id)
        return self._ensure_within_root(self._root / tenant_seg / subj_hash)

    @staticmethod
    def _atomic_write_bytes(target: Path, payload: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.parent / f".{target.name}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            tmp_path.write_bytes(payload)
            os.replace(tmp_path, target)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    @staticmethod
    def _unlink_file_and_prune(target: Path, stop_root: Path) -> bool:
        if not target.exists():
            return False
        if not target.is_file():
            raise InvalidInputError("Attachment blob target is not a regular file.")
        target.unlink()
        parent = target.parent
        while parent != stop_root and parent.is_relative_to(stop_root):
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        return True

    async def put_blob(
        self,
        ctx: RequestContext,
        *,
        attachment_id: str,
        subject_id: str,
        data: bytes,
        media_type: str,
    ) -> StoredBlobResult:
        del media_type
        tenant_seg = _validate_path_segment(ctx.tenant_id, "tenant_id")
        att_seg = _validate_path_segment(attachment_id, "attachment_id")
        subject_hash = compute_subject_key_hash(tenant_seg, subject_id)
        sha256 = hashlib.sha256(data).hexdigest()

        if self._kms is not None and self._repo is not None:
            key_rec, dek = await get_or_create_subject_dek(self._repo, self._kms, ctx, subject_id)
            payload = encrypt_attachment_bytes(
                dek,
                data,
                tenant_id=tenant_seg,
                subject_key_hash=subject_hash,
                attachment_id=att_seg,
                key_id=key_rec.id,
            )
            ext = "enc"
            encrypted = True
            kek_id: str | None = key_rec.kek_id
        else:
            payload = bytes(data)
            ext = "bin"
            encrypted = False
            kek_id = None

        rel_uri = f"{_LOCAL_SCHEME}{tenant_seg}/{subject_hash}/{att_seg}.{ext}"
        target_path, _ = self._resolve_blob_uri(rel_uri)
        await asyncio.to_thread(self._atomic_write_bytes, target_path, payload)
        return StoredBlobResult(
            storage_backend="local",
            blob_uri=rel_uri,
            encrypted=encrypted,
            kek_id=kek_id,
            subject_key_hash=subject_hash,
            sha256=sha256,
            byte_size=len(data),
        )

    async def get_blob(
        self,
        ctx: RequestContext,
        *,
        blob_uri: str,
        subject_id: str,
        encrypted: bool,
        expected_sha256: str | None = None,
    ) -> bytes:
        tenant_seg = _validate_path_segment(ctx.tenant_id, "tenant_id")
        target_path, (uri_tenant, uri_subj_hash, file_seg) = self._resolve_blob_uri(blob_uri)
        expected_subj_hash = compute_subject_key_hash(tenant_seg, subject_id)
        if uri_tenant != tenant_seg or uri_subj_hash != expected_subj_hash:
            raise ArchiveIntegrityError("Attachment blob scope does not match tenant/subject.")
        if not await asyncio.to_thread(target_path.is_file):
            raise ArchiveIntegrityError("Local attachment blob not found.")
        raw_bytes = await asyncio.to_thread(target_path.read_bytes)

        if encrypted:
            if self._kms is None or self._repo is None:
                raise ConfigurationError(
                    "KMS provider is required to decrypt encrypted local attachment blobs."
                )
            attachment_id = file_seg[:-4] if file_seg.endswith(".enc") else Path(file_seg).stem
            return await decrypt_with_subject_dek(
                self._repo,
                self._kms,
                ctx,
                subject_id=subject_id,
                attachment_id=attachment_id,
                ciphertext=raw_bytes,
                expected_sha256=expected_sha256,
            )

        if file_seg.endswith(".enc"):
            raise ArchiveIntegrityError(
                "Encrypted attachment blob cannot be read with encrypted=False."
            )
        if expected_sha256 is not None:
            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            if not hmac.compare_digest(actual_sha, expected_sha256.strip().lower()):
                raise ArchiveIntegrityError("Local attachment blob SHA-256 integrity mismatch.")
        return raw_bytes

    async def delete_blob(self, ctx: RequestContext, *, blob_uri: str) -> bool:
        tenant_seg = _validate_path_segment(ctx.tenant_id, "tenant_id")
        target_path, (uri_tenant, _, _) = self._resolve_blob_uri(blob_uri)
        if uri_tenant != tenant_seg:
            raise PermissionError("Cross-tenant attachment blob deletion denied.")
        return await asyncio.to_thread(
            self._unlink_file_and_prune, target_path, self._resolved_root()
        )

    async def blob_exists(self, ctx: RequestContext, *, blob_uri: str) -> bool:
        tenant_seg = _validate_path_segment(ctx.tenant_id, "tenant_id")
        target_path, (uri_tenant, _, _) = self._resolve_blob_uri(blob_uri)
        if uri_tenant != tenant_seg:
            raise PermissionError("Cross-tenant attachment blob probe denied.")
        return await asyncio.to_thread(target_path.is_file)

    async def count_subject_blobs(self, tenant_id: str, subject_id: str) -> int:
        subject_dir = self._subject_dir(tenant_id, subject_id)

        def _count() -> int:
            if not subject_dir.is_dir():
                return 0
            return sum(1 for entry in subject_dir.iterdir() if entry.is_file())

        return await asyncio.to_thread(_count)

    async def delete_subject_blobs(self, tenant_id: str, subject_id: str) -> int:
        subject_dir = self._subject_dir(tenant_id, subject_id)
        stop_root = self._resolved_root()

        def _delete_all() -> int:
            if not subject_dir.is_dir():
                return 0
            deleted = 0
            for entry in list(subject_dir.iterdir()):
                if entry.is_file():
                    entry.unlink()
                    deleted += 1
            parent = subject_dir
            while parent != stop_root and parent.is_relative_to(stop_root):
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
            return deleted

        return await asyncio.to_thread(_delete_all)


class S3AttachmentBlobStore(AttachmentBlobStore):
    """Team-mode S3/MinIO encrypted attachment blob store sharing per-subject KMS DEKs."""

    def __init__(
        self,
        *,
        archive: ColdArchiveBackend | None,
        repo: StorageRepository | None,
        kms: KmsProvider | None,
    ) -> None:
        if repo is None:
            raise ConfigurationError("S3AttachmentBlobStore requires a StorageRepository.")
        if kms is None or kms.provider_name == "disabled":
            raise ConfigurationError(
                "S3AttachmentBlobStore requires an active KmsProvider "
                "(set MEMOHUB_KMS_MASTER_KEY or HTTP KMS settings)."
            )
        if archive is None or not archive.enabled:
            raise ConfigurationError(
                "S3AttachmentBlobStore requires an enabled ColdArchiveBackend "
                "(set MEMOHUB_ENABLE_ARCHIVE=true and configure S3/MinIO settings)."
            )
        self._archive = archive
        self._repo = repo
        self._kms = kms
        self._known_keys: dict[tuple[str, str], set[str]] = {}

    def _parse_blob_uri(self, blob_uri: str) -> tuple[str, str, str, str]:
        """Parse s3://bucket/key into (object_key, tenant_id, subject_key_hash, attachment_id)."""
        if not isinstance(blob_uri, str) or not blob_uri.strip():
            raise InvalidInputError("Attachment blob_uri must be a non-empty string.")
        raw = blob_uri.strip()
        if not raw.startswith(_S3_SCHEME) or "\x00" in raw:
            raise InvalidInputError(f"Invalid S3 attachment blob_uri: {blob_uri!r}")
        rest = raw[len(_S3_SCHEME) :]
        bucket, sep, object_key = rest.partition("/")
        if not bucket or not sep or not object_key:
            raise InvalidInputError(f"Malformed S3 attachment blob_uri: {blob_uri!r}")
        expected_bucket = getattr(self._archive, "bucket", "") or ""
        if expected_bucket and bucket != expected_bucket:
            raise ArchiveIntegrityError(
                f"S3 attachment blob_uri bucket {bucket!r} does not match configured bucket."
            )
        clean_key = object_key.lstrip("/")
        segments = clean_key.split("/")
        if any(seg in {"", ".", ".."} for seg in segments):
            raise InvalidInputError(f"Unsafe S3 attachment object key: {clean_key!r}")

        clean_prefix = _clean_s3_prefix(self._archive.prefix)
        prefix_segs = [s for s in clean_prefix.split("/") if s] if clean_prefix else []
        expected_len = len(prefix_segs) + 4
        if len(segments) != expected_len or segments[: len(prefix_segs)] != prefix_segs:
            raise InvalidInputError(
                f"S3 attachment object key does not match expected prefix layout: {clean_key!r}"
            )
        att_marker, q_tenant, q_subj, q_leaf = segments[len(prefix_segs) :]
        if att_marker != "attachments" or not q_leaf.endswith(".enc"):
            raise InvalidInputError(f"Invalid S3 attachment key format: {clean_key!r}")
        tenant_id = unquote(q_tenant)
        subject_key_hash = unquote(q_subj)
        attachment_id = unquote(q_leaf[:-4])
        _validate_path_segment(tenant_id, "tenant_id")
        _validate_path_segment(subject_key_hash, "subject_key_hash")
        _validate_path_segment(attachment_id, "attachment_id")
        return clean_key, tenant_id, subject_key_hash, attachment_id

    async def _list_s3_prefix_v2(self, prefix: str) -> list[str] | None:
        """Query S3 ListObjectsV2 on S3CompatibleArchiveBackend; return None if unsupported."""
        if not isinstance(self._archive, S3CompatibleArchiveBackend):
            return None
        collected: list[str] = []
        token: str | None = None
        for _ in range(_MAX_LIST_PAGES):
            url, headers = _sign_s3_list_v2_request(
                endpoint=self._archive._endpoint,
                bucket=self._archive._bucket,
                prefix=prefix,
                region=self._archive._region,
                access_key=self._archive._access_key,
                secret_key=self._archive._secret_key,
                path_style=self._archive._path_style,
                continuation_token=token,
            )
            client = self._archive._get_client(url)
            try:
                resp = await client.request("GET", url, headers=headers)
            except httpx.HTTPError as exc:
                detail = self._archive._redact(str(exc))
                raise ArchiveIntegrityError(
                    f"S3 ListObjectsV2 transport failure: {detail}"
                ) from None
            if resp.status_code in {404, 405, 501}:
                return None
            if resp.status_code != 200:
                detail = self._archive._redact(f"HTTP {resp.status_code}: {resp.text[:240]}")
                raise ArchiveIntegrityError(f"S3 ListObjectsV2 failed ({detail})")
            try:
                page_keys, next_token = _parse_s3_list_v2_xml(resp.content)
            except ET.ParseError as exc:
                raise ArchiveIntegrityError(
                    f"S3 ListObjectsV2 returned invalid XML: {exc}"
                ) from None
            collected.extend(page_keys)
            if not next_token or next_token == token:
                break
            token = next_token
        return collected

    async def list_subject_keys(self, tenant_id: str, subject_id: str) -> list[str]:
        """List live S3 object keys under `{prefix}/attachments/{tenant}/{subject_hash}/`."""
        tenant_seg = _validate_path_segment(tenant_id, "tenant_id")
        subject_hash = compute_subject_key_hash(tenant_seg, subject_id)
        subj_prefix = build_attachment_subject_prefix(
            self._archive.prefix,
            tenant_id=tenant_seg,
            subject_key_hash=subject_hash,
        )

        # 1. Duck-typed listing support (e.g. in-memory test archive or extended backend).
        for attr_name in ("list_objects", "list_keys", "list_prefix"):
            list_fn = getattr(self._archive, attr_name, None)
            if callable(list_fn):
                res: Any = list_fn(subj_prefix)
                if inspect.isawaitable(res):
                    res = await res
                return sorted(
                    {
                        str(k).lstrip("/")
                        for k in res
                        if str(k).lstrip("/").startswith(subj_prefix)
                    }
                )

        # 2. Native AWS S3 ListObjectsV2 for S3CompatibleArchiveBackend.
        s3_keys = await self._list_s3_prefix_v2(subj_prefix)
        if s3_keys is not None:
            return sorted(dict.fromkeys(k.lstrip("/") for k in s3_keys))

        # 3. Fallback: verify tracked keys via archive.head_object().
        tracked = list(self._known_keys.get((tenant_seg, subject_hash), ()))
        live: list[str] = []
        for key in sorted(tracked):
            if await self._archive.head_object(key):
                live.append(key)
            else:
                self._known_keys.get((tenant_seg, subject_hash), set()).discard(key)
        return live

    async def put_blob(
        self,
        ctx: RequestContext,
        *,
        attachment_id: str,
        subject_id: str,
        data: bytes,
        media_type: str,
    ) -> StoredBlobResult:
        del media_type
        tenant_seg = _validate_path_segment(ctx.tenant_id, "tenant_id")
        att_seg = _validate_path_segment(attachment_id, "attachment_id")
        subject_hash = compute_subject_key_hash(tenant_seg, subject_id)
        sha256 = hashlib.sha256(data).hexdigest()

        key_rec, dek = await get_or_create_subject_dek(self._repo, self._kms, ctx, subject_id)
        ciphertext = encrypt_attachment_bytes(
            dek,
            data,
            tenant_id=tenant_seg,
            subject_key_hash=subject_hash,
            attachment_id=att_seg,
            key_id=key_rec.id,
        )
        object_key = build_attachment_object_key(
            self._archive.prefix,
            tenant_id=tenant_seg,
            subject_key_hash=subject_hash,
            attachment_id=att_seg,
        )
        blob_uri = await self._archive.put_bytes(
            object_key,
            ciphertext,
            content_type="application/octet-stream",
        )
        self._known_keys.setdefault((tenant_seg, subject_hash), set()).add(object_key)
        return StoredBlobResult(
            storage_backend="s3",
            blob_uri=blob_uri,
            encrypted=True,
            kek_id=key_rec.kek_id,
            subject_key_hash=subject_hash,
            sha256=sha256,
            byte_size=len(data),
        )

    async def get_blob(
        self,
        ctx: RequestContext,
        *,
        blob_uri: str,
        subject_id: str,
        encrypted: bool,
        expected_sha256: str | None = None,
    ) -> bytes:
        if not encrypted:
            raise ArchiveIntegrityError(
                "S3 attachment blobs are always encrypted; refusing plaintext read."
            )
        tenant_seg = _validate_path_segment(ctx.tenant_id, "tenant_id")
        expected_subj_hash = compute_subject_key_hash(tenant_seg, subject_id)
        object_key, uri_tenant, uri_subj_hash, attachment_id = self._parse_blob_uri(blob_uri)
        if uri_tenant != tenant_seg or uri_subj_hash != expected_subj_hash:
            raise ArchiveIntegrityError("S3 attachment blob scope does not match tenant/subject.")
        ciphertext = await self._archive.get_bytes(object_key)
        return await decrypt_with_subject_dek(
            self._repo,
            self._kms,
            ctx,
            subject_id=subject_id,
            attachment_id=attachment_id,
            ciphertext=ciphertext,
            expected_sha256=expected_sha256,
        )

    async def delete_blob(self, ctx: RequestContext, *, blob_uri: str) -> bool:
        tenant_seg = _validate_path_segment(ctx.tenant_id, "tenant_id")
        object_key, uri_tenant, uri_subj_hash, _ = self._parse_blob_uri(blob_uri)
        if uri_tenant != tenant_seg:
            raise PermissionError("Cross-tenant S3 attachment blob deletion denied.")
        deleted = await self._archive.delete_object(object_key)
        bucket_set = self._known_keys.get((tenant_seg, uri_subj_hash))
        if bucket_set is not None:
            bucket_set.discard(object_key)
            if not bucket_set:
                self._known_keys.pop((tenant_seg, uri_subj_hash), None)
        return deleted

    async def blob_exists(self, ctx: RequestContext, *, blob_uri: str) -> bool:
        tenant_seg = _validate_path_segment(ctx.tenant_id, "tenant_id")
        object_key, uri_tenant, _, _ = self._parse_blob_uri(blob_uri)
        if uri_tenant != tenant_seg:
            raise PermissionError("Cross-tenant S3 attachment blob probe denied.")
        return await self._archive.head_object(object_key)

    async def count_subject_blobs(self, tenant_id: str, subject_id: str) -> int:
        keys = await self.list_subject_keys(tenant_id, subject_id)
        return len(keys)

    async def delete_subject_blobs(self, tenant_id: str, subject_id: str) -> int:
        tenant_seg = _validate_path_segment(tenant_id, "tenant_id")
        subject_hash = compute_subject_key_hash(tenant_seg, subject_id)
        listed = await self.list_subject_keys(tenant_seg, subject_id)
        tracked = self._known_keys.get((tenant_seg, subject_hash), set())
        all_keys = sorted(set(listed) | set(tracked))
        if not all_keys:
            self._known_keys.pop((tenant_seg, subject_hash), None)
            return 0
        deleted = await self._archive.delete_objects(all_keys)
        self._known_keys.pop((tenant_seg, subject_hash), None)
        return deleted


def build_attachment_blob_store(
    cfg: Settings,
    *,
    repo: StorageRepository,
    kms: KmsProvider | None,
    archive: ColdArchiveBackend | None,
) -> AttachmentBlobStore:
    """Build dual-profile AttachmentBlobStore (Team -> S3+KMS fail-fast, Personal -> Local)."""
    if cfg.mode == "team":
        if archive is None or not archive.enabled:
            raise ConfigurationError(
                "Team mode multimodal attachments require an enabled S3/MinIO ColdArchiveBackend "
                "(set MEMOHUB_ENABLE_ARCHIVE=true and configure S3 settings)."
            )
        if kms is None or kms.provider_name == "disabled":
            raise ConfigurationError(
                "Team mode multimodal attachments require an active KmsProvider "
                "(set MEMOHUB_KMS_MASTER_KEY or HTTP KMS settings)."
            )
        return S3AttachmentBlobStore(archive=archive, repo=repo, kms=kms)

    active_kms = kms if (kms is not None and kms.provider_name != "disabled") else None
    return LocalAttachmentBlobStore(
        cfg.attachment_dir,
        repo=repo,
        kms=active_kms,
    )

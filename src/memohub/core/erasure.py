"""HMAC-SHA256 tamper-evident deletion certificate signing and verification (v1.0-M2)."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime
from typing import Any

from memohub.config import Settings
from memohub.core.guard import WriteGuard
from memohub.core.kms import parse_master_key
from memohub.exceptions import ConfigurationError
from memohub.models import (
    CertificateVerifyResponse,
    DeletionCertificate,
    ErasureRequestRecord,
    ErasureStatus,
    PostScanVerificationResult,
    compute_subject_key_hash,
    utc_now,
)

SCHEMA_VERSION = "1.0"
SIGNATURE_ALGORITHM = "hmac-sha256"
_KMS_SIGNING_DOMAIN = b"memohub-erasure-cert-signing-v1"
_PERSONAL_SIGNING_DOMAIN = b"memohub-personal-cert-v1"
_PII_ONLY_GUARD = WriteGuard(block_prompt_injection=False)


def redact_erasure_audit_space_id(
    tenant_id: str,
    space_id: str | None,
    *,
    subject_id: str | None = None,
) -> str | None:
    """Idempotently hash personal:<owner> and scrub subject_id PII for erasure audit records."""
    if space_id is None or space_id == "":
        return space_id
    if space_id.startswith("personal:"):
        owner = space_id[len("personal:") :]
        if not owner or owner.startswith("sha256:"):
            return space_id
        return f"personal:sha256:{compute_subject_key_hash(tenant_id, owner)}"
    if subject_id:
        subj_token = f"sha256:{compute_subject_key_hash(tenant_id, subject_id)}"
        if subject_id in space_id:
            return space_id.replace(subject_id, subj_token)
    return space_id


def sanitize_erasure_reason(
    reason: str,
    *,
    subject_id: str | None = None,
) -> str:
    """Scrub plaintext subject_id and PII/secrets from erasure reason before audit signing."""
    if not reason:
        return ""
    scrubbed = reason
    if subject_id:
        scrubbed = scrubbed.replace(subject_id, "[REDACTED_SUBJECT]")
        stripped_subject = subject_id.strip()
        if stripped_subject and stripped_subject != subject_id:
            scrubbed = scrubbed.replace(stripped_subject, "[REDACTED_SUBJECT]")
    guarded = _PII_ONLY_GUARD.inspect_and_redact(scrubbed)
    return guarded.sanitized_text


def resolve_erasure_signing_key(cfg: Settings) -> tuple[bytes, str]:
    """Resolve (32-byte HMAC signing key, signing_key_id) with fail-fast Team guard."""
    explicit_key = cfg.erasure_cert_signing_key.strip()
    if explicit_key:
        return (
            hashlib.sha256(explicit_key.encode("utf-8")).digest(),
            "erasure-hmac-v1",
        )

    kms_raw = cfg.kms_master_key.strip()
    if kms_raw:
        master_key = parse_master_key(cfg.kms_master_key)
        derived = hmac.new(master_key, _KMS_SIGNING_DOMAIN, hashlib.sha256).digest()
        kek_id = cfg.kms_key_id.strip() or "master-v1"
        return (derived, f"kms-derived:{kek_id}")

    if cfg.mode == "personal":
        derived = hmac.new(
            _PERSONAL_SIGNING_DOMAIN,
            cfg.sqlite_path.encode("utf-8"),
            hashlib.sha256,
        ).digest()
        return (derived, "personal-local-v1")

    raise ConfigurationError(
        "MEMOHUB_ERASURE_CERT_SIGNING_KEY (or MEMOHUB_KMS_MASTER_KEY) is required "
        "to sign deletion certificates in team mode."
    )


def canonical_certificate_bytes(payload: dict[str, Any]) -> bytes:
    """Serialize a certificate payload dict into deterministic canonical UTF-8 JSON bytes."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _normalize_utc(dt: datetime | None) -> datetime:
    effective = dt if dt is not None else utc_now()
    if effective.tzinfo is None:
        return effective.replace(tzinfo=UTC)
    return effective.astimezone(UTC)


def _normalize_space_id(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    return value


def build_and_sign_deletion_certificate(
    *,
    request_id: str,
    tenant_id: str,
    space_id: str | None,
    subject_id_hash: str,
    requested_by: str,
    reason: str,
    erased_counts: dict[str, int],
    destroyed_key_ids: list[str],
    post_scan: PostScanVerificationResult,
    cfg: Settings,
    issued_at: datetime | None = None,
    certificate_archive_uri: str | None = None,
) -> tuple[DeletionCertificate, dict[str, Any]]:
    """Build and HMAC-SHA256 sign a zero-PII DeletionCertificate and its canonical payload."""
    signing_key, signing_key_id = resolve_erasure_signing_key(cfg)
    effective_issued_at = _normalize_utc(issued_at)
    issued_at_iso = effective_issued_at.isoformat().replace("+00:00", "Z")
    normalized_space_id = _normalize_space_id(space_id)
    sorted_key_ids = sorted(destroyed_key_ids)
    key_destroyed = bool(sorted_key_ids)
    normalized_counts = {str(k): int(v) for k, v in sorted(erased_counts.items())}
    status = ErasureStatus.COMPLETED if post_scan.verified_zero else ErasureStatus.FAILED

    canonical_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "request_id": request_id,
        "tenant_id": tenant_id,
        "space_id": normalized_space_id,
        "subject_id_hash": subject_id_hash,
        "requested_by": requested_by,
        "reason": reason,
        "status": status.value,
        "erased_counts": normalized_counts,
        "destroyed_key_ids": sorted_key_ids,
        "key_destroyed": key_destroyed,
        "post_scan": post_scan.model_dump(mode="json"),
        "issued_at": issued_at_iso,
        "signature_algorithm": SIGNATURE_ALGORITHM,
        "signing_key_id": signing_key_id,
    }
    if certificate_archive_uri:
        canonical_payload["certificate_archive_uri"] = certificate_archive_uri

    raw_bytes = canonical_certificate_bytes(canonical_payload)
    certificate_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    signature = hmac.new(signing_key, raw_bytes, hashlib.sha256).hexdigest()

    certificate = DeletionCertificate(
        request_id=request_id,
        tenant_id=tenant_id,
        space_id=normalized_space_id,
        subject_id_hash=subject_id_hash,
        requested_by=requested_by,
        reason=reason,
        status=status,
        erased_counts=normalized_counts,
        destroyed_key_ids=sorted_key_ids,
        key_destroyed=key_destroyed,
        post_scan=post_scan,
        issued_at=effective_issued_at,
        certificate_sha256=certificate_sha256,
        signature_algorithm=SIGNATURE_ALGORITHM,
        signing_key_id=signing_key_id,
        signature=signature,
        certificate_archive_uri=certificate_archive_uri or None,
    )
    return certificate, canonical_payload


def _fail_verify(
    record: ErasureRequestRecord,
    *,
    tampered: bool,
    reason: str,
) -> CertificateVerifyResponse:
    return CertificateVerifyResponse(
        request_id=record.id,
        valid=False,
        tampered=tampered,
        verified_zero_residue=False,
        signature_algorithm=record.signature_algorithm,
        signing_key_id=record.signing_key_id,
        reason=reason,
    )


def verify_deletion_certificate(
    record: ErasureRequestRecord,
    cfg: Settings,
) -> CertificateVerifyResponse:
    """Verify SHA-256 digest, constant-time HMAC-SHA256 signature, and DB column consistency."""
    cert = record.certificate
    if not isinstance(cert, dict) or not cert:
        return _fail_verify(
            record,
            tampered=True,
            reason="Certificate payload is missing or empty.",
        )

    if record.signature_algorithm != SIGNATURE_ALGORITHM:
        return _fail_verify(
            record,
            tampered=True,
            reason=f"Unsupported or tampered signature_algorithm: {record.signature_algorithm!r}.",
        )

    try:
        raw_bytes = canonical_certificate_bytes(cert)
    except (TypeError, ValueError):
        return _fail_verify(
            record,
            tampered=True,
            reason="Certificate payload is not canonically JSON-serializable.",
        )

    computed_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    if not hmac.compare_digest(computed_sha256, record.certificate_sha256):
        return _fail_verify(
            record,
            tampered=True,
            reason="Certificate SHA-256 digest mismatch.",
        )

    try:
        signing_key, resolved_key_id = resolve_erasure_signing_key(cfg)
    except ConfigurationError as exc:
        return _fail_verify(
            record,
            tampered=False,
            reason=str(exc),
        )

    computed_sig = hmac.new(signing_key, raw_bytes, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed_sig, record.signature):
        return _fail_verify(
            record,
            tampered=True,
            reason="Certificate HMAC-SHA256 signature mismatch.",
        )

    if record.signing_key_id != resolved_key_id:
        return _fail_verify(
            record,
            tampered=True,
            reason="Record signing_key_id does not match active signing key.",
        )

    if cert.get("request_id") != record.id:
        return _fail_verify(
            record,
            tampered=True,
            reason="Record id does not match signed certificate request_id.",
        )
    if cert.get("tenant_id") != record.tenant_id:
        return _fail_verify(
            record,
            tampered=True,
            reason="Record tenant_id does not match signed certificate tenant_id.",
        )

    if "space_id" not in cert:
        return _fail_verify(
            record,
            tampered=True,
            reason="Signed certificate payload is missing space_id.",
        )
    cert_space_raw = cert["space_id"]
    if cert_space_raw is not None and not isinstance(cert_space_raw, str):
        return _fail_verify(
            record,
            tampered=True,
            reason="Signed certificate space_id has invalid type.",
        )
    if _normalize_space_id(cert_space_raw) != _normalize_space_id(record.space_id):
        return _fail_verify(
            record,
            tampered=True,
            reason="Record space_id does not match signed certificate space_id.",
        )

    if cert.get("subject_id_hash") != record.subject_id_hash:
        return _fail_verify(
            record,
            tampered=True,
            reason="Record subject_id_hash does not match signed certificate.",
        )
    if cert.get("requested_by") != record.requested_by:
        return _fail_verify(
            record,
            tampered=True,
            reason="Record requested_by does not match signed certificate.",
        )
    if cert.get("reason") != record.reason:
        return _fail_verify(
            record,
            tampered=True,
            reason="Record reason does not match signed certificate.",
        )
    if cert.get("status") != record.status.value:
        return _fail_verify(
            record,
            tampered=True,
            reason="Record status does not match signed certificate.",
        )
    if cert.get("signing_key_id") != record.signing_key_id:
        return _fail_verify(
            record,
            tampered=True,
            reason="Record signing_key_id does not match signed certificate.",
        )
    if cert.get("signature_algorithm") != record.signature_algorithm:
        return _fail_verify(
            record,
            tampered=True,
            reason="Record signature_algorithm does not match signed certificate.",
        )

    cert_post_scan = cert.get("post_scan")
    if not isinstance(cert_post_scan, dict):
        return _fail_verify(
            record,
            tampered=True,
            reason="Signed certificate post_scan payload is missing or invalid.",
        )
    cert_verified_zero = cert_post_scan.get("verified_zero")
    if not isinstance(cert_verified_zero, bool) or (
        cert_verified_zero is not record.post_scan.verified_zero
    ):
        return _fail_verify(
            record,
            tampered=True,
            reason="Record post_scan.verified_zero does not match signed certificate.",
        )
    if (
        cert_post_scan.get("total_residue") != record.post_scan.total_residue
        or cert_post_scan.get("db_residue") != record.post_scan.db_residue
        or cert_post_scan.get("active_subject_keys_residue")
        != record.post_scan.active_subject_keys_residue
        or cert_post_scan.get("redis_cache_keys_residue")
        != record.post_scan.redis_cache_keys_residue
        or cert_post_scan.get("s3_archive_objects_residue")
        != record.post_scan.s3_archive_objects_residue
        or cert_post_scan.get("md_files_residue") != record.post_scan.md_files_residue
    ):
        return _fail_verify(
            record,
            tampered=True,
            reason="Record post_scan counts do not match signed certificate.",
        )

    expected_status = (
        ErasureStatus.COMPLETED.value
        if record.post_scan.verified_zero
        else ErasureStatus.FAILED.value
    )
    if record.status.value != expected_status:
        return _fail_verify(
            record,
            tampered=True,
            reason="Record status is inconsistent with post_scan.verified_zero.",
        )

    cert_destroyed = cert.get("destroyed_key_ids")
    if not isinstance(cert_destroyed, list) or cert_destroyed != sorted(record.destroyed_key_ids):
        return _fail_verify(
            record,
            tampered=True,
            reason="Record destroyed_key_ids do not match signed certificate.",
        )
    if cert.get("key_destroyed") is not bool(cert_destroyed):
        return _fail_verify(
            record,
            tampered=True,
            reason="Signed certificate key_destroyed flag is inconsistent with destroyed_key_ids.",
        )

    if cert.get("erased_counts") != record.erased_counts:
        return _fail_verify(
            record,
            tampered=True,
            reason="Record erased_counts do not match signed certificate.",
        )

    return CertificateVerifyResponse(
        request_id=record.id,
        valid=True,
        tampered=False,
        verified_zero_residue=bool(record.post_scan.verified_zero),
        signature_algorithm=record.signature_algorithm,
        signing_key_id=record.signing_key_id,
        reason="ok",
    )

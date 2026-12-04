"""TDD tests for KmsProvider envelope encryption, S3 SigV4 cold archive, and 13-table residue."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from memohub.config import Settings
from memohub.core.cold_archive import (
    ARCHIVE_CIPHERTEXT_MAGIC,
    NoopArchiveBackend,
    S3CompatibleArchiveBackend,
    build_archive_backend,
    build_archive_object_key,
    decrypt_archive_payload,
    encrypt_archive_payload,
)
from memohub.core.kms import (
    DisabledKmsProvider,
    HttpKmsProvider,
    LocalMasterKeyProvider,
    build_dek_aad,
    build_kms_provider,
    generate_dek,
    parse_master_key,
)
from memohub.eval_runner import _count_erasure_residue
from memohub.exceptions import ArchiveIntegrityError, ConfigurationError, CryptoShreddedError
from memohub.models import (
    ColdArchiveBlob,
    ExtractStatus,
    MemorySource,
    RequestContext,
    SpaceKind,
    SpaceRecord,
    SubjectKeyRecord,
    SubjectKeyStatus,
    Visibility,
    compute_subject_key_hash,
)
from memohub.storage.sqlite_repo import SqliteRepository

_TEST_MASTER_HEX = "0123456789abcdef" * 4  # 64 hex chars = 32 bytes
_TEST_MASTER_B64 = base64.b64encode(bytes.fromhex(_TEST_MASTER_HEX)).decode("ascii")
_TEST_MASTER_URLSAFE_NOPAD = (
    base64.urlsafe_b64encode(bytes.fromhex(_TEST_MASTER_HEX)).decode("ascii").rstrip("=")
)


def _verify_aws_sigv4(
    request: httpx.Request,
    *,
    access_key: str,
    secret_key: str,
    region: str,
    service: str = "s3",
) -> None:
    """Independently verify AWS4-HMAC-SHA256 Authorization signature on an httpx.Request."""
    auth = request.headers.get("authorization", "")
    assert auth.startswith("AWS4-HMAC-SHA256 "), f"Missing SigV4 prefix: {auth!r}"
    amz_date = request.headers.get("x-amz-date", "")
    assert len(amz_date) == 16 and amz_date.endswith("Z")
    date_stamp = amz_date[:8]

    payload = request.content
    expected_payload_hash = hashlib.sha256(payload).hexdigest()
    assert request.headers.get("x-amz-content-sha256") == expected_payload_hash

    parts: dict[str, str] = {}
    for item in auth[len("AWS4-HMAC-SHA256 ") :].split(","):
        k, v = item.strip().split("=", 1)
        parts[k] = v

    expected_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    assert parts["Credential"] == f"{access_key}/{expected_scope}"

    signed_headers = parts["SignedHeaders"].split(";")
    assert "host" in signed_headers
    assert "x-amz-date" in signed_headers
    assert "x-amz-content-sha256" in signed_headers
    assert signed_headers == sorted(signed_headers)

    canonical_headers = ""
    for hdr in signed_headers:
        val = " ".join(request.headers[hdr].strip().split())
        canonical_headers += f"{hdr}:{val}\n"

    split_url = urlsplit(str(request.url))
    canonical_uri = split_url.path or "/"
    canonical_query = split_url.query

    canonical_request = "\n".join(
        [
            request.method.upper(),
            canonical_uri,
            canonical_query,
            canonical_headers,
            parts["SignedHeaders"],
            expected_payload_hash,
        ]
    )
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            expected_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    def _sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = _sign(f"AWS4{secret_key}".encode(), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, service)
    k_signing = _sign(k_service, "aws4_request")
    expected_sig = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    assert parts["Signature"] == expected_sig


# ---------------------------------------------------------------------------
# 1. KMS Provider Tests (Local + HTTP + Factory)
# ---------------------------------------------------------------------------


def test_parse_master_key_formats_and_secret_redaction() -> None:
    expected = bytes.fromhex(_TEST_MASTER_HEX)
    assert parse_master_key(_TEST_MASTER_HEX) == expected
    assert parse_master_key(_TEST_MASTER_B64) == expected
    assert parse_master_key(_TEST_MASTER_URLSAFE_NOPAD) == expected

    secret_garbage = "super-secret-invalid-master-key-xyz"
    for bad in ("", "   ", "abcd", secret_garbage, base64.b64encode(b"short16byteskey!").decode()):
        with pytest.raises(ConfigurationError) as exc_info:
            parse_master_key(bad)
        assert secret_garbage not in str(exc_info.value)


async def test_local_kms_wrap_unwrap_aad_isolation_and_crypto_shred() -> None:
    kms = LocalMasterKeyProvider(_TEST_MASTER_HEX, kek_id="master-v1")
    assert kms.provider_name == "local"
    assert kms.kek_id == "master-v1"

    alice_hash = compute_subject_key_hash("tenant_a", "alice")
    bob_hash = compute_subject_key_hash("tenant_a", "bob")
    dek = generate_dek()
    assert len(dek) == 32

    wrapped_1, nonce_1 = await kms.wrap_dek(
        dek, tenant_id="tenant_a", subject_id_hash=alice_hash, key_id="skey_1"
    )
    wrapped_2, nonce_2 = await kms.wrap_dek(
        dek, tenant_id="tenant_a", subject_id_hash=alice_hash, key_id="skey_1"
    )
    assert wrapped_1 != wrapped_2
    assert nonce_1 != nonce_2

    rec = SubjectKeyRecord(
        id="skey_1",
        tenant_id="tenant_a",
        subject_id_hash=alice_hash,
        kms_provider="local",
        kek_id="master-v1",
        wrapped_dek=wrapped_1,
        dek_nonce=nonce_1,
    )
    assert await kms.unwrap_dek(rec) == dek
    assert (
        await kms.unwrap_dek(
            rec, expected_tenant_id="tenant_a", expected_subject_id_hash=alice_hash
        )
        == dek
    )

    # Cross-tenant AAD rejection (both mutated record and expected_tenant_id)
    with pytest.raises(ArchiveIntegrityError):
        await kms.unwrap_dek(rec.model_copy(update={"tenant_id": "tenant_b"}))
    with pytest.raises(ArchiveIntegrityError):
        await kms.unwrap_dek(rec, expected_tenant_id="tenant_b")

    # Cross-subject and cross-key_id AAD rejection
    with pytest.raises(ArchiveIntegrityError):
        await kms.unwrap_dek(rec.model_copy(update={"subject_id_hash": bob_hash}))
    with pytest.raises(ArchiveIntegrityError):
        await kms.unwrap_dek(rec, expected_subject_id_hash=bob_hash)
    with pytest.raises(ArchiveIntegrityError):
        await kms.unwrap_dek(rec.model_copy(update={"id": "skey_other"}))

    # Ciphertext tamper & wrong master key -> ArchiveIntegrityError
    raw_ct = bytearray(base64.b64decode(wrapped_1))
    raw_ct[-1] ^= 0xFF
    tampered = rec.model_copy(update={"wrapped_dek": base64.b64encode(bytes(raw_ct)).decode()})
    with pytest.raises(ArchiveIntegrityError):
        await kms.unwrap_dek(tampered)

    other_kms = LocalMasterKeyProvider("ff" * 32, kek_id="master-v2")
    with pytest.raises(ArchiveIntegrityError):
        await other_kms.unwrap_dek(rec)

    # Destroyed key or empty wrapped_dek -> CryptoShreddedError
    with pytest.raises(CryptoShreddedError):
        await kms.unwrap_dek(
            rec.model_copy(
                update={
                    "status": SubjectKeyStatus.DESTROYED,
                    "wrapped_dek": "",
                    "dek_nonce": "",
                    "destroyed_at": datetime.now(UTC),
                }
            )
        )
    with pytest.raises(CryptoShreddedError):
        await kms.unwrap_dek(rec.model_copy(update={"wrapped_dek": ""}))


async def test_http_kms_provider_validation_wrap_unwrap_and_tamper_handling() -> None:
    # Reject missing/insecure/userinfo URLs and missing token
    for bad_url in (
        "",
        "http://kms.public.example.com",
        "ftp://127.0.0.1:8443",
        "https://user:pass@kms.example.com",
        "https://kms.example.com/v1?foo=bar",
    ):
        with pytest.raises(ConfigurationError):
            HttpKmsProvider(bad_url, token="tok_secret")
    with pytest.raises(ConfigurationError):
        HttpKmsProvider("https://kms.example.com", token="")

    secret_token = "kms-bearer-secret-98765"
    local_delegate = LocalMasterKeyProvider(_TEST_MASTER_HEX, kek_id="hsm-kek-1")
    requests_seen: list[httpx.Request] = []
    inject_status: dict[str, int] = {"status": 200}

    async def _handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        assert request.headers.get("authorization") == f"Bearer {secret_token}"
        if inject_status["status"] != 200:
            return httpx.Response(
                inject_status["status"],
                text=f"KMS denied for token {secret_token}",
            )
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/wrap"):
            dek_bytes = base64.b64decode(body["plaintext_dek_b64"])
            expected_aad = base64.b64encode(
                build_dek_aad(body["tenant_id"], body["subject_id_hash"], body["key_id"])
            ).decode("ascii")
            assert body["aad_b64"] == expected_aad
            w_dek, d_nonce = await local_delegate.wrap_dek(
                dek_bytes,
                tenant_id=body["tenant_id"],
                subject_id_hash=body["subject_id_hash"],
                key_id=body["key_id"],
            )
            return httpx.Response(200, json={"wrapped_dek": w_dek, "dek_nonce": d_nonce})
        if request.url.path.endswith("/unwrap"):
            rec = SubjectKeyRecord(
                id=body["key_id"],
                tenant_id=body["tenant_id"],
                subject_id_hash=body["subject_id_hash"],
                kms_provider="http",
                kek_id=body["kek_id"],
                wrapped_dek=body["wrapped_dek"],
                dek_nonce=body["dek_nonce"],
            )
            try:
                plain = await local_delegate.unwrap_dek(rec)
            except ArchiveIntegrityError:
                return httpx.Response(400, json={"error": "aad mismatch"})
            return httpx.Response(
                200, json={"plaintext_dek_b64": base64.b64encode(plain).decode("ascii")}
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        kms = HttpKmsProvider(
            "http://127.0.0.1:8443/kms",
            token=secret_token,
            kek_id="hsm-kek-1",
            http_client=client,
        )
        assert kms.provider_name == "http"

        subj_hash = compute_subject_key_hash("tenant_h", "alice")
        dek = generate_dek()
        wrapped, nonce = await kms.wrap_dek(
            dek, tenant_id="tenant_h", subject_id_hash=subj_hash, key_id="skey_h1"
        )
        rec = SubjectKeyRecord(
            id="skey_h1",
            tenant_id="tenant_h",
            subject_id_hash=subj_hash,
            kms_provider="http",
            kek_id="hsm-kek-1",
            wrapped_dek=wrapped,
            dek_nonce=nonce,
        )
        assert await kms.unwrap_dek(rec) == dek
        assert len(requests_seen) == 2

        # Destroyed key raises CryptoShreddedError WITHOUT issuing any HTTP request
        with pytest.raises(CryptoShreddedError):
            await kms.unwrap_dek(rec.model_copy(update={"status": SubjectKeyStatus.DESTROYED}))
        assert len(requests_seen) == 2

        # Cross-tenant tampered record rejected by remote KMS AAD -> ArchiveIntegrityError
        with pytest.raises(ArchiveIntegrityError):
            await kms.unwrap_dek(rec.model_copy(update={"tenant_id": "tenant_other"}))

        # HTTP error must redact Bearer token in exception message
        inject_status["status"] = 500
        with pytest.raises(ArchiveIntegrityError) as err:
            await kms.unwrap_dek(rec)
        assert secret_token not in str(err.value)


async def test_build_kms_provider_fail_fast_vs_disabled() -> None:
    disabled = build_kms_provider(Settings(enable_archive=False, kms_master_key=""))
    assert isinstance(disabled, DisabledKmsProvider)
    with pytest.raises(ConfigurationError):
        await disabled.wrap_dek(
            generate_dek(), tenant_id="t", subject_id_hash="h", key_id="k1"
        )

    # Enabled archive with missing master key or http creds MUST fail fast
    with pytest.raises(ConfigurationError):
        build_kms_provider(Settings(enable_archive=True, kms_provider="local", kms_master_key=""))
    with pytest.raises(ConfigurationError):
        build_kms_provider(
            Settings(enable_archive=True, kms_provider="http", kms_http_url="", kms_http_token="")
        )

    local = build_kms_provider(
        Settings(enable_archive=True, kms_provider="local", kms_master_key=_TEST_MASTER_B64)
    )
    assert isinstance(local, LocalMasterKeyProvider)


# ---------------------------------------------------------------------------
# 2. Archive Payload AES-256-GCM + S3 SigV4 Backend Tests
# ---------------------------------------------------------------------------


def test_archive_payload_encrypt_decrypt_and_integrity_checks() -> None:
    dek = generate_dek()
    other_dek = generate_dek()
    subj_hash = compute_subject_key_hash("tenant_a", "alice")
    plaintext = "超长中文日志与机密原文：PostgreSQL FORCE RLS + AES-256-GCM 归档测试 🚀"

    ct = encrypt_archive_payload(
        dek,
        plaintext,
        tenant_id="tenant_a",
        space_id="team:eng",
        source_id="src_001",
        subject_id_hash=subj_hash,
    )
    assert ct.startswith(ARCHIVE_CIPHERTEXT_MAGIC)
    assert b"PostgreSQL" not in ct
    assert "归档测试".encode() not in ct

    ct_sha = hashlib.sha256(ct).hexdigest()
    pt_sha = hashlib.sha256(plaintext.encode("utf-8")).hexdigest()

    restored = decrypt_archive_payload(
        dek,
        ct,
        tenant_id="tenant_a",
        space_id="team:eng",
        source_id="src_001",
        subject_id_hash=subj_hash,
        expected_ciphertext_sha256=ct_sha,
        expected_plaintext_sha256=pt_sha,
    )
    assert restored == plaintext

    # Tampered ciphertext byte -> ArchiveIntegrityError
    flipped = bytearray(ct)
    flipped[-1] ^= 0x01
    with pytest.raises(ArchiveIntegrityError):
        decrypt_archive_payload(
            dek,
            bytes(flipped),
            tenant_id="tenant_a",
            space_id="team:eng",
            source_id="src_001",
            subject_id_hash=subj_hash,
        )

    # Tampered magic header & truncated payload -> ArchiveIntegrityError
    with pytest.raises(ArchiveIntegrityError):
        decrypt_archive_payload(
            dek,
            b"BAD1" + ct[4:],
            tenant_id="tenant_a",
            space_id="team:eng",
            source_id="src_001",
            subject_id_hash=subj_hash,
        )
    with pytest.raises(ArchiveIntegrityError):
        decrypt_archive_payload(
            dek,
            b"MHA1short",
            tenant_id="tenant_a",
            space_id="team:eng",
            source_id="src_001",
            subject_id_hash=subj_hash,
        )

    # SHA-256 mismatch -> ArchiveIntegrityError
    with pytest.raises(ArchiveIntegrityError):
        decrypt_archive_payload(
            dek,
            ct,
            tenant_id="tenant_a",
            space_id="team:eng",
            source_id="src_001",
            subject_id_hash=subj_hash,
            expected_ciphertext_sha256="0" * 64,
        )
    with pytest.raises(ArchiveIntegrityError):
        decrypt_archive_payload(
            dek,
            ct,
            tenant_id="tenant_a",
            space_id="team:eng",
            source_id="src_001",
            subject_id_hash=subj_hash,
            expected_plaintext_sha256="0" * 64,
        )

    # Cross-tenant / cross-space / cross-source / wrong DEK -> ArchiveIntegrityError
    with pytest.raises(ArchiveIntegrityError):
        decrypt_archive_payload(
            dek,
            ct,
            tenant_id="tenant_b",
            space_id="team:eng",
            source_id="src_001",
            subject_id_hash=subj_hash,
        )
    with pytest.raises(ArchiveIntegrityError):
        decrypt_archive_payload(
            dek,
            ct,
            tenant_id="tenant_a",
            space_id="team:other",
            source_id="src_001",
            subject_id_hash=subj_hash,
        )
    with pytest.raises(ArchiveIntegrityError):
        decrypt_archive_payload(
            other_dek,
            ct,
            tenant_id="tenant_a",
            space_id="team:eng",
            source_id="src_001",
            subject_id_hash=subj_hash,
        )


async def test_build_archive_backend_noop_and_fail_fast_validation() -> None:
    noop = build_archive_backend(Settings(enable_archive=False))
    assert isinstance(noop, NoopArchiveBackend)
    assert noop.enabled is False
    assert await noop.head_object("any/key") is False
    assert await noop.delete_object("any/key") is False
    assert await noop.delete_objects(["k1", "k2"]) == 0
    with pytest.raises(ConfigurationError):
        await noop.put_bytes("k", b"data")
    with pytest.raises(ConfigurationError):
        await noop.get_bytes("k")

    # Missing required S3 settings when enable_archive=True -> ConfigurationError
    base_kwargs = {
        "enable_archive": True,
        "archive_s3_endpoint": "http://127.0.0.1:9000",
        "archive_s3_bucket": "memohub-archive",
        "archive_s3_access_key": "minioadmin",
        "archive_s3_secret_key": "minioadmin123",
    }
    for field in (
        "archive_s3_endpoint",
        "archive_s3_bucket",
        "archive_s3_access_key",
        "archive_s3_secret_key",
    ):
        bad_kwargs = dict(base_kwargs)
        bad_kwargs[field] = ""
        with pytest.raises(ConfigurationError):
            build_archive_backend(Settings(**bad_kwargs))

    # Plaintext http:// to public internet FQDN rejected; MinIO internal & loopback allowed
    with pytest.raises(ConfigurationError):
        build_archive_backend(
            Settings(**{**base_kwargs, "archive_s3_endpoint": "http://s3.amazonaws.com"})
        )
    minio_internal = build_archive_backend(
        Settings(**{**base_kwargs, "archive_s3_endpoint": "http://minio:9000"})
    )
    assert isinstance(minio_internal, S3CompatibleArchiveBackend)
    assert minio_internal.enabled is True


@pytest.mark.parametrize(
    ("path_style", "endpoint", "expected_host", "expected_path_prefix"),
    [
        (True, "http://minio:9000", "minio:9000", "/memohub-archive/"),
        (True, "http://127.0.0.1:9000", "127.0.0.1:9000", "/memohub-archive/"),
        (
            False,
            "https://s3.us-east-1.amazonaws.com",
            "memohub-archive.s3.us-east-1.amazonaws.com",
            "/",
        ),
    ],
)
async def test_s3_sigv4_path_style_and_virtual_hosted_crud(
    path_style: bool,
    endpoint: str,
    expected_host: str,
    expected_path_prefix: str,
) -> None:
    access_key = "AKIA_TEST_KEY"
    secret_key = "SUPER_SECRET_S3_KEY_DO_NOT_LEAK"
    region = "us-east-1"
    bucket = "memohub-archive"
    store: dict[str, bytes] = {}
    seen_requests: list[httpx.Request] = []

    async def _s3_handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        _verify_aws_sigv4(
            request, access_key=access_key, secret_key=secret_key, region=region
        )
        assert request.headers["host"] == expected_host
        assert request.url.path.startswith(expected_path_prefix)
        key = request.url.path[len(expected_path_prefix) :]
        if request.method == "PUT":
            store[key] = bytes(request.content)
            return httpx.Response(200)
        if request.method == "HEAD":
            return httpx.Response(200 if key in store else 404)
        if request.method == "GET":
            if key not in store:
                return httpx.Response(404, text="NoSuchKey")
            return httpx.Response(200, content=store[key])
        if request.method == "DELETE":
            if key not in store:
                return httpx.Response(404)
            del store[key]
            return httpx.Response(204)
        return httpx.Response(405)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_s3_handler)) as client:
        backend = S3CompatibleArchiveBackend(
            endpoint=endpoint,
            region=region,
            bucket=bucket,
            access_key=access_key,
            secret_key=secret_key,
            prefix="memohub",
            path_style=path_style,
            http_client=client,
        )
        subj_hash = compute_subject_key_hash("tenant_s3", "alice")
        obj_key = build_archive_object_key(
            "memohub",
            tenant_id="tenant_s3",
            space_id="team:eng",
            subject_id_hash=subj_hash,
            source_id="src_sigv4_1",
        )
        assert "alice" not in obj_key

        payload = b"MHA1" + b"\x00" * 36
        archive_uri = await backend.put_bytes(obj_key, payload)
        assert archive_uri == f"s3://{bucket}/{obj_key}"
        assert await backend.head_object(obj_key) is True
        assert await backend.get_bytes(obj_key) == payload

        # Delete & idempotent re-delete
        assert await backend.delete_object(obj_key) is True
        assert await backend.delete_object(obj_key) is False
        assert await backend.head_object(obj_key) is False

        with pytest.raises(ArchiveIntegrityError) as err:
            await backend.get_bytes(obj_key)
        assert secret_key not in str(err.value)
        assert access_key not in str(err.value)

        # Batch delete_objects deduplicates keys
        k1 = f"memohub/t/s/{subj_hash}/a.mha1"
        k2 = f"memohub/t/s/{subj_hash}/b.mha1"
        await backend.put_bytes(k1, payload)
        await backend.put_bytes(k2, payload)
        assert await backend.delete_objects([k1, k2, k1]) == 2
        assert len(store) == 0


# ---------------------------------------------------------------------------
# 3. eval_runner 13-Table Erasure Residue Verification
# ---------------------------------------------------------------------------


async def test_eval_runner_count_erasure_residue_detects_cold_archive_and_subject_keys(
    tmp_path: Path,
) -> None:
    repo = SqliteRepository(str(tmp_path / "residue13.db"), embedding_dim=8)
    await repo.init_schema()
    export_dir = tmp_path / "md_view"
    export_dir.mkdir()
    try:
        alice = RequestContext(
            tenant_id="t_res13", user_id="alice", agent_id="agent_a", roles=["owner"]
        )
        await repo.ensure_space(
            alice,
            SpaceRecord(
                id="personal:alice",
                tenant_id="t_res13",
                kind=SpaceKind.PERSONAL,
                owner_id="alice",
                default_visibility=Visibility.PRIVATE,
            ),
        )
        alice_hash = compute_subject_key_hash("t_res13", "alice")
        await repo.create_subject_key(
            alice,
            SubjectKeyRecord(
                id="skey_res13_1",
                tenant_id="t_res13",
                subject_id_hash=alice_hash,
                kms_provider="local",
                kek_id="master-v1",
                wrapped_dek="d3JhcA==",
                dek_nonce="bm9uY2U=",
            ),
        )
        src = MemorySource(
            id="src_res13_1",
            tenant_id="t_res13",
            space_id="personal:alice",
            subject_id="alice",
            content="Archived source for residue detection",
            content_hash=hashlib.md5(b"Archived source for residue detection").hexdigest(),
            extract_status=ExtractStatus.DONE,
            visibility=Visibility.PRIVATE,
        )
        await repo.save_source(alice, src)
        await repo.mark_source_archived(
            alice,
            ColdArchiveBlob(
                source_id="src_res13_1",
                tenant_id="t_res13",
                space_id="personal:alice",
                subject_id="alice",
                object_key=f"memohub/t_res13/personal%3Aalice/{alice_hash}/src_res13_1.mha1",
                archive_uri=f"s3://b/memohub/t_res13/personal%3Aalice/{alice_hash}/src_res13_1.mha1",
                key_id="skey_res13_1",
                ciphertext_sha256="a" * 64,
                plaintext_sha256="b" * 64,
                plaintext_bytes=37,
                ciphertext_bytes=69,
            ),
            placeholder="[ARCHIVED:src_res13_1]",
        )

        # Space-scoped and tenant-wide residue checks MUST report BOTH new tables
        res_scoped, details_scoped = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_res13",
            subject_id="alice",
            space_id="personal:alice",
        )
        assert res_scoped >= 2
        assert any("cold_archive_blobs" in d for d in details_scoped)
        assert any("subject_keys" in d for d in details_scoped)

        res_wide, details_wide = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_res13",
            subject_id="alice",
            space_id=None,
        )
        assert res_wide >= 2
        assert any("cold_archive_blobs" in d for d in details_wide)
        assert any("subject_keys" in d for d in details_wide)

        # After cascade_erase_subject -> strictly 0 residue (destroyed key has empty wrapped_dek)
        erased = await repo.cascade_erase_subject(alice, "personal:alice", "alice")
        assert erased["archive_blobs"] == 1
        assert erased["destroyed_keys"] == 1

        res_after, details_after = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_res13",
            subject_id="alice",
            space_id="personal:alice",
        )
        assert res_after == 0, details_after

        res_wide_after, details_wide_after = _count_erasure_residue(
            repo,
            export_dir,
            tenant_id="t_res13",
            subject_id="alice",
            space_id=None,
        )
        assert res_wide_after == 0, details_wide_after
    finally:
        await repo.close()

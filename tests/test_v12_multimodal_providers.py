"""Offline TDD tests for v1.2-M1 AttachmentBlobStore & pluggable multimodal parsers."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from memohub.config import Settings
from memohub.core.attachment_store import (
    ATTACHMENT_CIPHERTEXT_MAGIC,
    LocalAttachmentBlobStore,
    S3AttachmentBlobStore,
    build_attachment_blob_store,
    build_attachment_object_key,
    decrypt_attachment_bytes,
    encrypt_attachment_bytes,
    get_or_create_subject_dek,
)
from memohub.core.cold_archive import (
    ColdArchiveBackend,
    NoopArchiveBackend,
    S3CompatibleArchiveBackend,
    decrypt_archive_payload,
    encrypt_archive_payload,
)
from memohub.core.kms import DisabledKmsProvider, LocalMasterKeyProvider
from memohub.core.multimodal_parsers import (
    AsrClient,
    MarkdownCodeParser,
    MinerUClient,
    ParserRegistry,
    VlmClient,
    format_timestamp_mmss,
    validate_and_sniff_attachment,
)
from memohub.core.quota_cost import capture_model_usage
from memohub.exceptions import (
    ArchiveIntegrityError,
    ConfigurationError,
    CryptoShreddedError,
    InvalidInputError,
)
from memohub.models import (
    AttachmentModality,
    RequestContext,
    UsageOperation,
    compute_subject_key_hash,
)
from memohub.storage.sqlite_repo import SqliteRepository

_TEST_MASTER_HEX = "0123456789abcdef" * 4

_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 16
_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
_WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBPVP8 \x18\x00\x00\x00" + b"\x00" * 16
_PDF_BYTES = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"
_MP3_ID3_BYTES = b"ID3\x03\x00\x00\x00\x00\x00\x10" + b"\x00" * 16
_MP3_SYNC_BYTES = b"\xff\xfb\x90\x64" + b"\x00" * 16
_WAV_BYTES = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00" + b"\x00" * 16
_OGG_BYTES = b"OggS\x00\x02" + b"\x00" * 20
_M4A_BYTES = b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00M4A isom"
_MP4_BYTES = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
_WEBM_BYTES = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82\x84webm"


async def _make_repo(tmp_path: Path, name: str = "att.db") -> SqliteRepository:
    repo = SqliteRepository(str(tmp_path / name), embedding_dim=16)
    await repo.init_schema()
    return repo


class _InMemoryArchiveBackend(ColdArchiveBackend):
    """In-memory ColdArchiveBackend test double with optional list_objects capability."""

    def __init__(self, *, bucket: str = "test-bucket", prefix: str = "memohub") -> None:
        self._bucket = bucket
        self._prefix = prefix
        self.objects: dict[str, bytes] = {}

    @property
    def enabled(self) -> bool:
        return True

    @property
    def prefix(self) -> str:
        return self._prefix

    @property
    def bucket(self) -> str:
        return self._bucket

    async def put_bytes(
        self,
        object_key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        del content_type
        key = object_key.lstrip("/")
        self.objects[key] = bytes(data)
        return self.build_archive_uri(key)

    async def get_bytes(self, object_key: str) -> bytes:
        key = object_key.lstrip("/")
        if key not in self.objects:
            raise ArchiveIntegrityError(f"Object {key!r} not found (404).")
        return self.objects[key]

    async def head_object(self, object_key: str) -> bool:
        return object_key.lstrip("/") in self.objects

    async def delete_object(self, object_key: str) -> bool:
        key = object_key.lstrip("/")
        return self.objects.pop(key, None) is not None

    async def list_objects(self, prefix: str) -> list[str]:
        clean = prefix.lstrip("/")
        return sorted(k for k in self.objects if k.startswith(clean))


class _MinimalInMemoryArchiveBackend(ColdArchiveBackend):
    """In-memory ColdArchiveBackend without list_objects (tests tracked-key + head_object path)."""

    def __init__(self, *, bucket: str = "min-bucket", prefix: str = "memohub") -> None:
        self._bucket = bucket
        self._prefix = prefix
        self.objects: dict[str, bytes] = {}

    @property
    def enabled(self) -> bool:
        return True

    @property
    def prefix(self) -> str:
        return self._prefix

    @property
    def bucket(self) -> str:
        return self._bucket

    async def put_bytes(
        self,
        object_key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        del content_type
        key = object_key.lstrip("/")
        self.objects[key] = bytes(data)
        return self.build_archive_uri(key)

    async def get_bytes(self, object_key: str) -> bytes:
        key = object_key.lstrip("/")
        if key not in self.objects:
            raise ArchiveIntegrityError(f"Object {key!r} not found.")
        return self.objects[key]

    async def head_object(self, object_key: str) -> bool:
        return object_key.lstrip("/") in self.objects

    async def delete_object(self, object_key: str) -> bool:
        key = object_key.lstrip("/")
        return self.objects.pop(key, None) is not None


# ---------------------------------------------------------------------------
# 1. Magic-Byte Sniffing & Spoofing Rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "payload", "declared", "expected_mime", "expected_modality"),
    [
        ("shot.png", _PNG_BYTES, "image/png", "image/png", AttachmentModality.IMAGE),
        ("photo.jpg", _JPEG_BYTES, "image/jpg", "image/jpeg", AttachmentModality.IMAGE),
        ("banner.webp", _WEBP_BYTES, None, "image/webp", AttachmentModality.IMAGE),
        ("spec.pdf", _PDF_BYTES, "application/pdf", "application/pdf", AttachmentModality.DOCUMENT),
        ("clip.mp3", _MP3_ID3_BYTES, "audio/mp3", "audio/mpeg", AttachmentModality.AUDIO),
        ("raw.mp3", _MP3_SYNC_BYTES, None, "audio/mpeg", AttachmentModality.AUDIO),
        ("voice.wav", _WAV_BYTES, "audio/x-wav", "audio/wav", AttachmentModality.AUDIO),
        ("memo.ogg", _OGG_BYTES, None, "audio/ogg", AttachmentModality.AUDIO),
        ("meeting.m4a", _M4A_BYTES, "audio/x-m4a", "audio/mp4", AttachmentModality.AUDIO),
        ("recording.m4a", _MP4_BYTES, None, "audio/mp4", AttachmentModality.AUDIO),
        ("demo.mp4", _MP4_BYTES, "video/mp4", "video/mp4", AttachmentModality.VIDEO),
        ("screen.webm", _WEBM_BYTES, "video/webm", "video/webm", AttachmentModality.VIDEO),
        ("audio.webm", _WEBM_BYTES, "audio/webm", "audio/webm", AttachmentModality.AUDIO),
        (
            "README.md",
            "# 中文设计文档\n内容".encode(),
            "text/markdown; charset=utf-8",
            "text/markdown",
            AttachmentModality.DOCUMENT,
        ),
        ("notes.txt", b"hello world", "text/plain", "text/plain", AttachmentModality.DOCUMENT),
        (
            "app.py",
            b"def run():\n    return 1\n",
            None,
            "text/x-python",
            AttachmentModality.DOCUMENT,
        ),
        (
            "web.tsx",
            b"export function App() {}",
            None,
            "text/typescript",
            AttachmentModality.DOCUMENT,
        ),
        (
            "util.jsx",
            b"export const f = () => 1;",
            None,
            "text/javascript",
            AttachmentModality.DOCUMENT,
        ),
        (
            "main.go",
            b"package main\nfunc main() {}\n",
            None,
            "text/x-go",
            AttachmentModality.DOCUMENT,
        ),
        ("lib.rs", b"pub fn hi() {}", None, "text/x-rust", AttachmentModality.DOCUMENT),
        (
            "init.sql",
            b"CREATE TABLE t (id INT);",
            None,
            "application/sql",
            AttachmentModality.DOCUMENT,
        ),
        (
            "cfg.json",
            b'{"a": 1}',
            "application/json",
            "application/json",
            AttachmentModality.DOCUMENT,
        ),
        (
            "deploy.yaml",
            b"mode: team\n",
            "text/yaml",
            "application/x-yaml",
            AttachmentModality.DOCUMENT,
        ),
        (
            "deploy.yml",
            b"mode: personal\n",
            None,
            "application/x-yaml",
            AttachmentModality.DOCUMENT,
        ),
    ],
)
def test_validate_and_sniff_attachment_supported_formats(
    filename: str,
    payload: bytes,
    declared: str | None,
    expected_mime: str,
    expected_modality: AttachmentModality,
) -> None:
    mime, modality = validate_and_sniff_attachment(filename, payload, declared)
    assert mime == expected_mime
    assert modality == expected_modality


def test_validate_and_sniff_attachment_rejects_empty_oversize_and_spoofing() -> None:
    # Empty & oversized
    with pytest.raises(InvalidInputError, match="empty"):
        validate_and_sniff_attachment("empty.png", b"")
    with pytest.raises(InvalidInputError, match="exceeds"):
        validate_and_sniff_attachment("big.png", _PNG_BYTES + b"0" * 64, max_bytes=32)

    # EXE / ELF / ZIP spoofing image or PDF or markdown
    pe_exe = b"MZ\x90\x00\x03\x00\x00\x00\x04\x00"
    elf_bin = b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 16
    zip_bin = b"PK\x03\x04\x14\x00\x00\x00"
    for bad_name, bad_bytes in (
        ("evil.png", pe_exe),
        ("evil.pdf", pe_exe),
        ("evil.md", pe_exe),
        ("evil.png", elf_bin),
        ("evil.pdf", zip_bin),
        ("random.png", b"not actually a png file at all"),
        ("random.pdf", b"plain text pretending to be pdf"),
        ("mismatch.pdf", _PNG_BYTES),
        ("mismatch.png", _PDF_BYTES),
        ("malware.exe", _PNG_BYTES),
        ("bad_utf8.md", b"\xff\xfe\x00\x01invalid"),
        ("binary_nul.py", b"print('hi')\x00\x01"),
        ("notes.md", _PDF_BYTES),
    ):
        with pytest.raises(InvalidInputError):
            validate_and_sniff_attachment(bad_name, bad_bytes)

    # Declared MIME conflicts with sniffed magic bytes
    with pytest.raises(InvalidInputError, match="conflicts"):
        validate_and_sniff_attachment(
            "photo.png", _PNG_BYTES, declared_media_type="application/pdf"
        )
    with pytest.raises(InvalidInputError, match="conflicts"):
        validate_and_sniff_attachment("notes.md", b"# Hello", declared_media_type="image/png")


# ---------------------------------------------------------------------------
# 2. LocalAttachmentBlobStore (Plain + KMS + Tamper + Traversal + Erase)
# ---------------------------------------------------------------------------


async def test_local_blob_store_plain_roundtrip_tamper_traversal_and_subject_erase(
    tmp_path: Path,
) -> None:
    root = tmp_path / "attachments"
    store = LocalAttachmentBlobStore(root)
    assert not store.encryption_enabled
    ctx = RequestContext(tenant_id="tenant_a", user_id="alice", agent_id="cli")
    payload = b"hello local attachment \xe4\xb8\xad\xe6\x96\x87"

    res = await store.put_blob(
        ctx,
        attachment_id="att_001",
        subject_id="alice",
        data=payload,
        media_type="text/plain",
    )
    assert res.storage_backend == "local"
    assert res.encrypted is False
    assert res.kek_id is None
    assert res.byte_size == len(payload)
    assert res.sha256 == hashlib.sha256(payload).hexdigest()
    assert res.subject_key_hash == compute_subject_key_hash("tenant_a", "alice")
    assert res.blob_uri.startswith("local://tenant_a/")
    assert res.blob_uri.endswith("/att_001.bin")

    # Roundtrip + SHA-256 verification
    loaded = await store.get_blob(
        ctx,
        blob_uri=res.blob_uri,
        subject_id="alice",
        encrypted=False,
        expected_sha256=res.sha256,
    )
    assert loaded == payload

    # Cross-subject or cross-tenant scope mismatch denied
    with pytest.raises(ArchiveIntegrityError):
        await store.get_blob(ctx, blob_uri=res.blob_uri, subject_id="bob", encrypted=False)
    other_ctx = RequestContext(tenant_id="tenant_b", user_id="alice", agent_id="cli")
    with pytest.raises(ArchiveIntegrityError):
        await store.get_blob(other_ctx, blob_uri=res.blob_uri, subject_id="alice", encrypted=False)
    with pytest.raises(PermissionError):
        await store.delete_blob(other_ctx, blob_uri=res.blob_uri)

    # Path traversal strictly blocked on put/get/delete
    for bad_uri in (
        "../../etc/passwd",
        "local://../../etc/passwd",
        "local://tenant_a/../tenant_b/att_001.bin",
        "local://tenant_a/sub/../../escape.bin",
        "/etc/passwd",
        "C:\\Windows\\System32\\drivers\\etc\\hosts",
        "s3://bucket/key",
    ):
        with pytest.raises(InvalidInputError):
            await store.get_blob(ctx, blob_uri=bad_uri, subject_id="alice", encrypted=False)
        with pytest.raises(InvalidInputError):
            await store.delete_blob(ctx, blob_uri=bad_uri)

    with pytest.raises(InvalidInputError):
        await store.put_blob(
            ctx, attachment_id="../evil", subject_id="alice", data=b"x", media_type="text/plain"
        )

    # Disk tamper -> SHA-256 verification raises ArchiveIntegrityError
    disk_file = root / "tenant_a" / res.subject_key_hash / "att_001.bin"
    assert disk_file.is_file()
    disk_file.write_bytes(b"tampered-bytes")
    with pytest.raises(ArchiveIntegrityError, match="SHA-256"):
        await store.get_blob(
            ctx,
            blob_uri=res.blob_uri,
            subject_id="alice",
            encrypted=False,
            expected_sha256=res.sha256,
        )

    # Add second blob, verify count & delete_subject_blobs removes all cleanly
    await store.put_blob(
        ctx, attachment_id="att_002", subject_id="alice", data=b"second", media_type="text/plain"
    )
    assert await store.count_subject_blobs("tenant_a", "alice") == 2
    deleted = await store.delete_subject_blobs("tenant_a", "alice")
    assert deleted == 2
    assert await store.count_subject_blobs("tenant_a", "alice") == 0
    assert await store.delete_blob(ctx, blob_uri=res.blob_uri) is False
    await store.aclose()


async def test_local_blob_store_kms_envelope_tamper_and_crypto_shred(tmp_path: Path) -> None:
    repo = await _make_repo(tmp_path, "local_kms.db")
    kms = LocalMasterKeyProvider(_TEST_MASTER_HEX, kek_id="personal-kek-v1")
    root = tmp_path / "enc_attachments"
    store = LocalAttachmentBlobStore(root, repo=repo, kms=kms)
    assert store.encryption_enabled
    ctx = RequestContext(tenant_id="tenant_p", user_id="alice", agent_id="cli")
    secret_payload = b"top-secret screenshot bytes \x89PNG\r\n\x1a\n"

    try:
        res = await store.put_blob(
            ctx,
            attachment_id="att_enc_1",
            subject_id="alice",
            data=secret_payload,
            media_type="image/png",
        )
        assert res.encrypted is True
        assert res.kek_id == "personal-kek-v1"
        assert res.blob_uri.endswith("/att_enc_1.enc")

        # Raw file on disk MUST be MHAT ciphertext, never plaintext
        disk_file = root / "tenant_p" / res.subject_key_hash / "att_enc_1.enc"
        raw_ct = disk_file.read_bytes()
        assert raw_ct.startswith(ATTACHMENT_CIPHERTEXT_MAGIC)
        assert secret_payload not in raw_ct

        # Decrypt roundtrip succeeds
        plain = await store.get_blob(
            ctx,
            blob_uri=res.blob_uri,
            subject_id="alice",
            encrypted=True,
            expected_sha256=res.sha256,
        )
        assert plain == secret_payload

        # Refuses reading .enc file with encrypted=False
        with pytest.raises(ArchiveIntegrityError):
            await store.get_blob(
                ctx, blob_uri=res.blob_uri, subject_id="alice", encrypted=False
            )

        # Flipping a ciphertext byte -> ArchiveIntegrityError (GCM auth tag failure)
        corrupted = bytearray(raw_ct)
        corrupted[-1] ^= 0xFF
        disk_file.write_bytes(bytes(corrupted))
        with pytest.raises(ArchiveIntegrityError):
            await store.get_blob(
                ctx, blob_uri=res.blob_uri, subject_id="alice", encrypted=True
            )

        # Restore valid ciphertext, then shred subject DEK -> CryptoShreddedError
        disk_file.write_bytes(raw_ct)
        destroyed = await repo.destroy_subject_keys(ctx, "alice")
        assert destroyed == 1
        with pytest.raises(CryptoShreddedError):
            await store.get_blob(
                ctx, blob_uri=res.blob_uri, subject_id="alice", encrypted=True
            )
    finally:
        await store.aclose()
        await repo.close()


# ---------------------------------------------------------------------------
# 3. S3AttachmentBlobStore (Shared DEK, Tamper, CryptoShred, ListV2, Factory)
# ---------------------------------------------------------------------------


async def test_s3_blob_store_shared_subject_dek_tamper_shred_and_erasure(tmp_path: Path) -> None:
    repo = await _make_repo(tmp_path, "team_s3.db")
    kms = LocalMasterKeyProvider(_TEST_MASTER_HEX, kek_id="team-kek-v1")
    archive = _InMemoryArchiveBackend(bucket="memohub-prod", prefix="prod")
    ctx = RequestContext(tenant_id="tenant_t", user_id="alice", agent_id="agent_1")
    ctx_bob = RequestContext(tenant_id="tenant_t", user_id="bob", agent_id="agent_2")

    try:
        # Missing KMS / Archive / Repo -> fail-fast ConfigurationError
        with pytest.raises(ConfigurationError):
            S3AttachmentBlobStore(archive=archive, repo=repo, kms=None)
        with pytest.raises(ConfigurationError):
            S3AttachmentBlobStore(archive=archive, repo=repo, kms=DisabledKmsProvider())
        with pytest.raises(ConfigurationError):
            S3AttachmentBlobStore(archive=NoopArchiveBackend(), repo=repo, kms=kms)
        with pytest.raises(ConfigurationError):
            S3AttachmentBlobStore(archive=archive, repo=None, kms=kms)

        store = S3AttachmentBlobStore(archive=archive, repo=repo, kms=kms)
        att_data = _PNG_BYTES + b"team architecture diagram"

        res = await store.put_blob(
            ctx,
            attachment_id="att_s3_1",
            subject_id="alice",
            data=att_data,
            media_type="image/png",
        )
        assert res.storage_backend == "s3"
        assert res.encrypted is True
        assert res.kek_id == "team-kek-v1"
        expected_key = build_attachment_object_key(
            "prod",
            tenant_id="tenant_t",
            subject_key_hash=res.subject_key_hash,
            attachment_id="att_s3_1",
        )
        assert expected_key == f"prod/attachments/tenant_t/{res.subject_key_hash}/att_s3_1.enc"
        assert res.blob_uri == f"s3://memohub-prod/{expected_key}"
        assert expected_key in archive.objects
        assert att_data not in archive.objects[expected_key]

        # Verify SAME per-subject DEK in subject_keys is shared with cold archive encryption
        key_rec_before, dek = await get_or_create_subject_dek(repo, kms, ctx, "alice")
        cold_ct = encrypt_archive_payload(
            dek,
            "cold L0 source content for alice",
            tenant_id="tenant_t",
            space_id="team_alpha",
            source_id="src_1",
            subject_id_hash=res.subject_key_hash,
        )
        assert (
            decrypt_archive_payload(
                dek,
                cold_ct,
                tenant_id="tenant_t",
                space_id="team_alpha",
                source_id="src_1",
                subject_id_hash=res.subject_key_hash,
            )
            == "cold L0 source content for alice"
        )
        # Second attachment reuses the exact same active subject key (no duplicate key row)
        res2 = await store.put_blob(
            ctx,
            attachment_id="att_s3_2",
            subject_id="alice",
            data=b"second blob",
            media_type="text/plain",
        )
        active_key_ids = await repo.list_active_subject_key_ids(ctx, "alice")
        assert active_key_ids == [key_rec_before.id]

        # Authorized teammate reading Alice's attachment with subject_id="alice" succeeds
        loaded = await store.get_blob(
            ctx_bob,
            blob_uri=res.blob_uri,
            subject_id="alice",
            encrypted=True,
            expected_sha256=res.sha256,
        )
        assert loaded == att_data

        # Direct ciphertext tamper in S3 -> ArchiveIntegrityError
        orig_ct = archive.objects[expected_key]
        tampered = bytearray(orig_ct)
        tampered[-2] ^= 0xAA
        archive.objects[expected_key] = bytes(tampered)
        with pytest.raises(ArchiveIntegrityError):
            await store.get_blob(
                ctx,
                blob_uri=res.blob_uri,
                subject_id="alice",
                encrypted=True,
                expected_sha256=res.sha256,
            )
        archive.objects[expected_key] = orig_ct

        # Refuses encrypted=False on S3
        with pytest.raises(ArchiveIntegrityError):
            await store.get_blob(ctx, blob_uri=res.blob_uri, subject_id="alice", encrypted=False)

        # RTBF DEK shredding renders orphaned S3 ciphertext permanently unrecoverable
        shredded_count = await repo.destroy_subject_keys(ctx, "alice")
        assert shredded_count == 1
        with pytest.raises(CryptoShreddedError):
            await store.get_blob(ctx, blob_uri=res.blob_uri, subject_id="alice", encrypted=True)

        # Subject blob counting & bulk deletion
        assert await store.count_subject_blobs("tenant_t", "alice") == 2
        assert len(await store.list_subject_keys("tenant_t", "alice")) == 2
        deleted_n = await store.delete_subject_blobs("tenant_t", "alice")
        assert deleted_n == 2
        assert await store.count_subject_blobs("tenant_t", "alice") == 0
        # Missing object after deletion -> ArchiveIntegrityError
        with pytest.raises(ArchiveIntegrityError):
            await store.get_blob(ctx, blob_uri=res2.blob_uri, subject_id="alice", encrypted=True)
    finally:
        await repo.close()


async def test_s3_blob_store_with_sigv4_mock_transport_list_v2_and_minimal_fallback(
    tmp_path: Path,
) -> None:
    repo = await _make_repo(tmp_path, "s3_sigv4.db")
    kms = LocalMasterKeyProvider(_TEST_MASTER_HEX, kek_id="sigv4-kek")
    ctx = RequestContext(tenant_id="tenant_s", user_id="alice", agent_id="cli")

    bucket = "att-bucket"
    objects: dict[str, bytes] = {}
    list_v2_calls: list[dict[str, list[str]]] = []

    async def _s3_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization", "").startswith("AWS4-HMAC-SHA256 ")
        parts = urlsplit(str(request.url))
        qs = parse_qs(parts.query)
        path = parts.path.lstrip("/")
        if request.method == "GET" and qs.get("list-type") == ["2"]:
            list_v2_calls.append(qs)
            prefix = qs.get("prefix", [""])[0]
            matched = sorted(k for k in objects if k.startswith(prefix))
            items_xml = "".join(f"<Contents><Key>{k}</Key></Contents>" for k in matched)
            xml_body = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                f"<IsTruncated>false</IsTruncated>{items_xml}"
                "</ListBucketResult>"
            )
            return httpx.Response(200, content=xml_body.encode("utf-8"))

        assert path.startswith(f"{bucket}/")
        obj_key = path[len(bucket) + 1 :]
        if request.method == "PUT":
            objects[obj_key] = bytes(request.content)
            return httpx.Response(200)
        if request.method == "GET":
            if obj_key not in objects:
                return httpx.Response(404)
            return httpx.Response(200, content=objects[obj_key])
        if request.method == "HEAD":
            return httpx.Response(200 if obj_key in objects else 404)
        if request.method == "DELETE":
            return httpx.Response(204 if objects.pop(obj_key, None) is not None else 404)
        return httpx.Response(405)

    s3_backend = S3CompatibleArchiveBackend(
        endpoint="http://127.0.0.1:9000",
        bucket=bucket,
        access_key="minioadmin",
        secret_key="miniosecret",
        prefix="mh",
        transport=httpx.MockTransport(_s3_handler),
    )
    try:
        store = S3AttachmentBlobStore(archive=s3_backend, repo=repo, kms=kms)
        res = await store.put_blob(
            ctx,
            attachment_id="att_v4_1",
            subject_id="alice",
            data=b"sigv4 payload",
            media_type="text/plain",
        )
        assert await store.get_blob(
            ctx,
            blob_uri=res.blob_uri,
            subject_id="alice",
            encrypted=True,
            expected_sha256=res.sha256,
        ) == b"sigv4 payload"
        assert await store.count_subject_blobs("tenant_s", "alice") == 1
        assert len(list_v2_calls) == 1
        assert await store.delete_subject_blobs("tenant_s", "alice") == 1
        assert await store.count_subject_blobs("tenant_s", "alice") == 0

        # Also test minimal ColdArchiveBackend without list_objects (tracked + head_object)
        min_archive = _MinimalInMemoryArchiveBackend()
        min_store = S3AttachmentBlobStore(archive=min_archive, repo=repo, kms=kms)
        res_min = await min_store.put_blob(
            ctx,
            attachment_id="att_min_1",
            subject_id="alice",
            data=b"minimal payload",
            media_type="text/plain",
        )
        assert await min_store.count_subject_blobs("tenant_s", "alice") == 1
        assert await min_store.delete_blob(ctx, blob_uri=res_min.blob_uri) is True
        assert await min_store.count_subject_blobs("tenant_s", "alice") == 0
    finally:
        await s3_backend.aclose()
        await repo.close()


async def test_build_attachment_blob_store_dual_profile_factory(tmp_path: Path) -> None:
    repo = await _make_repo(tmp_path, "factory.db")
    kms = LocalMasterKeyProvider(_TEST_MASTER_HEX, kek_id="kek-1")
    archive = _InMemoryArchiveBackend()
    try:
        # Personal without KMS -> unencrypted LocalAttachmentBlobStore
        cfg_personal = Settings(
            _env_file=None,
            mode="personal",
            attachment_dir=str(tmp_path / "p_att"),
        )
        p_store = build_attachment_blob_store(
            cfg_personal, repo=repo, kms=DisabledKmsProvider(), archive=NoopArchiveBackend()
        )
        assert isinstance(p_store, LocalAttachmentBlobStore)
        assert not p_store.encryption_enabled

        # Personal with KMS -> encrypted LocalAttachmentBlobStore
        p_enc_store = build_attachment_blob_store(
            cfg_personal, repo=repo, kms=kms, archive=NoopArchiveBackend()
        )
        assert isinstance(p_enc_store, LocalAttachmentBlobStore)
        assert p_enc_store.encryption_enabled

        # Team without archive or KMS -> fail-fast ConfigurationError
        cfg_team = Settings(_env_file=None, mode="team")
        with pytest.raises(ConfigurationError):
            build_attachment_blob_store(
                cfg_team, repo=repo, kms=kms, archive=NoopArchiveBackend()
            )
        with pytest.raises(ConfigurationError):
            build_attachment_blob_store(
                cfg_team, repo=repo, kms=DisabledKmsProvider(), archive=archive
            )

        # Team with KMS + enabled archive -> S3AttachmentBlobStore
        t_store = build_attachment_blob_store(cfg_team, repo=repo, kms=kms, archive=archive)
        assert isinstance(t_store, S3AttachmentBlobStore)
    finally:
        await repo.close()


def test_attachment_bytes_aad_binding() -> None:
    dek = bytes.fromhex(_TEST_MASTER_HEX)
    subj_hash = compute_subject_key_hash("tenant_a", "alice")
    ct = encrypt_attachment_bytes(
        dek,
        b"payload",
        tenant_id="tenant_a",
        subject_key_hash=subj_hash,
        attachment_id="att_1",
        key_id="skey_1",
    )
    assert (
        decrypt_attachment_bytes(
            dek,
            ct,
            tenant_id="tenant_a",
            subject_key_hash=subj_hash,
            attachment_id="att_1",
            expected_key_id="skey_1",
        )
        == b"payload"
    )
    # Cross-attachment AAD mismatch rejected
    with pytest.raises(ArchiveIntegrityError):
        decrypt_attachment_bytes(
            dek,
            ct,
            tenant_id="tenant_a",
            subject_key_hash=subj_hash,
            attachment_id="att_2",
        )


# ---------------------------------------------------------------------------
# 4. VlmClient (Vision Payload, Usage Capture, Config Fail-Fast, Redaction)
# ---------------------------------------------------------------------------


async def test_vlm_client_fail_fast_vision_payload_usage_and_redaction() -> None:
    # Missing api_key / base_url / model -> ConfigurationError
    for bad_cfg in (
        Settings(_env_file=None, vlm_base_url="https://vlm.example/v1", vlm_model="qwen-vl"),
        Settings(_env_file=None, vlm_api_key="k", vlm_base_url="", vlm_model="qwen-vl"),
        Settings(
            _env_file=None,
            vlm_api_key="k",
            vlm_base_url="https://vlm.example/v1",
            vlm_model="",
        ),
    ):
        with pytest.raises(ConfigurationError):
            await VlmClient(bad_cfg).parse_image("img.png", _PNG_BYTES, media_type="image/png")

    seen_payloads: list[dict[str, Any]] = []
    secret_key = "vlm-secret-token-99999"

    async def _vlm_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "https://vlm.example.com/v1/chat/completions"
        assert request.headers.get("authorization") == f"Bearer {secret_key}"
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "model": "qwen2.5-vl-72b",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "架构图显示 MemoHub 使用 PostgreSQL 16 + pgvector。",
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 310,
                    "completion_tokens": 42,
                    "total_tokens": 352,
                },
            },
        )

    cfg = Settings(
        _env_file=None,
        vlm_base_url="https://vlm.example.com/v1",
        vlm_api_key=secret_key,
        vlm_model="qwen2.5-vl-72b",
    )
    client = VlmClient(cfg, transport=httpx.MockTransport(_vlm_handler))
    with capture_model_usage() as captured:
        result = await client.parse_image(
            "arch.png",
            _PNG_BYTES,
            media_type="image/png",
            prompt_hint="Describe the database tier.",
        )

    assert len(seen_payloads) == 1
    user_content = seen_payloads[0]["messages"][1]["content"]
    assert user_content[0]["text"] == "Describe the database tier."
    expected_uri = f"data:image/png;base64,{base64.b64encode(_PNG_BYTES).decode('ascii')}"
    assert user_content[1]["image_url"]["url"] == expected_uri

    assert result.parser_provider == "vlm"
    assert result.usage_operation == UsageOperation.VLM
    assert result.modality == AttachmentModality.IMAGE
    assert result.prompt_tokens == 310
    assert result.completion_tokens == 42
    assert result.model_name == "qwen2.5-vl-72b"
    assert "PostgreSQL 16" in result.text
    assert len(captured) == 1
    assert captured[0].prompt_tokens == 310
    assert captured[0].completion_tokens == 42
    assert captured[0].total_tokens == 352

    # HTTP error must redact API key
    async def _err_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(500, text=f"Upstream rejected key {secret_key}")

    err_client = VlmClient(cfg, transport=httpx.MockTransport(_err_handler))
    with pytest.raises(RuntimeError) as exc_info:
        await err_client.parse_image("arch.png", _PNG_BYTES, media_type="image/png")
    assert secret_key not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
    await client.aclose()


# ---------------------------------------------------------------------------
# 5. MinerUClient (cloud_v4 Async Polling + Zip & self_hosted Sync)
# ---------------------------------------------------------------------------


async def test_mineru_client_cloud_v4_async_polling_and_zip_download() -> None:
    # Missing API key in cloud_v4 -> ConfigurationError
    with pytest.raises(ConfigurationError):
        await MinerUClient(
            Settings(_env_file=None, mineru_mode="cloud_v4", mineru_api_key="")
        ).parse_document("paper.pdf", _PDF_BYTES)

    # Build in-memory zip with full.md
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr(
            "paper/full.md",
            "# MinerU Report\n\n| Metric | Value |\n| --- | --- |\n| QPS | 1200 |\n",
        )
    zip_bytes = zip_buf.getvalue()

    poll_calls = 0
    secret_key = "mineru-secret-888"

    async def _cloud_handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_calls
        url = str(request.url)
        if request.method == "POST" and url == "https://mineru.example/api/v4/extract/task":
            assert request.headers.get("authorization") == f"Bearer {secret_key}"
            body = json.loads(request.content.decode("utf-8"))
            assert body["filename"] == "paper.pdf"
            assert base64.b64decode(body["content_base64"]) == _PDF_BYTES
            return httpx.Response(200, json={"code": 0, "data": {"task_id": "task_pdf_42"}})
        if request.method == "GET" and url == "https://mineru.example/api/v4/extract/task/task_pdf_42":
            poll_calls += 1
            if poll_calls == 1:
                return httpx.Response(200, json={"code": 0, "data": {"state": "running"}})
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "state": "done",
                        "full_zip_url": "https://cdn.mineru.example/results/task_pdf_42.zip",
                    },
                },
            )
        if request.method == "GET" and url == "https://cdn.mineru.example/results/task_pdf_42.zip":
            return httpx.Response(200, content=zip_bytes)
        return httpx.Response(404)

    cfg = Settings(
        _env_file=None,
        mineru_mode="cloud_v4",
        mineru_base_url="https://mineru.example/api/v4",
        mineru_api_key=secret_key,
        mineru_poll_interval_s=0.001,
        mineru_timeout_s=5.0,
    )
    client = MinerUClient(cfg, transport=httpx.MockTransport(_cloud_handler))
    result = await client.parse_document("paper.pdf", _PDF_BYTES)
    assert poll_calls == 2
    assert result.parser_provider == "mineru:cloud_v4"
    assert result.usage_operation == UsageOperation.PARSE
    assert result.modality == AttachmentModality.DOCUMENT
    assert "# MinerU Report" in result.text
    assert "| QPS | 1200 |" in result.text
    assert result.metadata["task_id"] == "task_pdf_42"
    assert result.metadata["polls"] == 2
    await client.aclose()


async def test_mineru_client_self_hosted_sync_and_config_validation() -> None:
    # Missing URL in self_hosted -> ConfigurationError
    with pytest.raises(ConfigurationError):
        await MinerUClient(
            Settings(_env_file=None, mineru_mode="self_hosted", mineru_base_url="")
        ).parse_document("doc.pdf", _PDF_BYTES)

    async def _self_hosted_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "http://127.0.0.1:8000/file_parse"
        assert b"%PDF-1.7" in request.content
        return httpx.Response(
            200,
            json={
                "results": {
                    "doc": {
                        "md_content": "# Self-Hosted PDF\n\nParsed without cloud key.",
                    }
                }
            },
        )

    cfg = Settings(
        _env_file=None,
        mineru_mode="self_hosted",
        mineru_base_url="http://127.0.0.1:8000",
        mineru_api_key="",
    )
    client = MinerUClient(cfg, transport=httpx.MockTransport(_self_hosted_handler))
    result = await client.parse_document("doc.pdf", _PDF_BYTES)
    assert result.parser_provider == "mineru:self_hosted"
    assert result.usage_operation == UsageOperation.PARSE
    assert "Self-Hosted PDF" in result.text
    await client.aclose()


# ---------------------------------------------------------------------------
# 6. AsrClient (OpenAI Multipart, DashScope Async, Optional ffmpeg)
# ---------------------------------------------------------------------------


async def test_asr_client_openai_multipart_and_timestamps() -> None:
    assert format_timestamp_mmss(0.0) == "[00:00]"
    assert format_timestamp_mmss(65.9) == "[01:05]"

    # Missing config -> fail-fast ConfigurationError
    with pytest.raises(ConfigurationError):
        bad_asr_cfg = Settings(
            _env_file=None,
            asr_mode="openai",
            asr_api_key="",
            asr_base_url="https://a.test/v1",
            asr_model="whisper-1",
        )
        await AsrClient(bad_asr_cfg).parse_media(
            "voice.wav",
            _WAV_BYTES,
            media_type="audio/wav",
            modality=AttachmentModality.AUDIO,
        )

    async def _openai_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "https://asr.example/v1/audio/transcriptions"
        assert request.headers.get("authorization") == "Bearer asr-key-1"
        assert b"whisper-1" in request.content
        assert b"WAVEfmt" in request.content
        return httpx.Response(
            200,
            json={
                "language": "zh",
                "duration": 18.4,
                "text": "大家好 今天讨论发布计划",
                "segments": [
                    {"start": 0.0, "end": 4.2, "text": "大家好"},
                    {"start": 65.1, "end": 70.0, "text": "今天讨论发布计划"},
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 15, "total_tokens": 35},
            },
        )

    cfg = Settings(
        _env_file=None,
        asr_mode="openai",
        asr_base_url="https://asr.example/v1",
        asr_api_key="asr-key-1",
        asr_model="whisper-1",
    )
    client = AsrClient(cfg, transport=httpx.MockTransport(_openai_handler))
    with capture_model_usage() as captured:
        result = await client.parse_media(
            "standup.wav",
            _WAV_BYTES,
            media_type="audio/wav",
            modality=AttachmentModality.AUDIO,
            prompt_hint="MemoHub standup",
        )
    assert result.parser_provider == "asr:openai"
    assert result.usage_operation == UsageOperation.ASR
    assert result.modality == AttachmentModality.AUDIO
    assert result.text == "[00:00] 大家好\n[01:05] 今天讨论发布计划"
    assert result.metadata["language"] == "zh"
    assert len(captured) == 1
    assert captured[0].total_tokens == 35
    await client.aclose()


async def test_asr_client_dashscope_async_and_video_without_ffmpeg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    poll_calls = 0

    async def _dashscope_handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_calls
        url = str(request.url)
        if request.method == "POST" and url == "https://dashscope.example/api/v1/services/audio/asr/transcription":
            assert request.headers.get("x-dashscope-async") == "enable"
            assert request.headers.get("authorization") == "Bearer ds-secret"
            return httpx.Response(200, json={"output": {"task_id": "ds_job_7"}})
        if request.method == "GET" and url == "https://dashscope.example/api/v1/tasks/ds_job_7":
            poll_calls += 1
            if poll_calls == 1:
                return httpx.Response(200, json={"output": {"task_status": "RUNNING"}})
            return httpx.Response(
                200,
                json={
                    "output": {
                        "task_status": "SUCCEEDED",
                        "results": [
                            {
                                "subtask_status": "SUCCEEDED",
                                "transcription_url": "https://oss.example/ds_job_7.json",
                            }
                        ],
                    }
                },
            )
        if request.method == "GET" and url == "https://oss.example/ds_job_7.json":
            return httpx.Response(
                200,
                json={
                    "transcripts": [
                        {
                            "sentences": [
                                {"begin_time": 0, "text": "Opening remarks"},
                                {"begin_time": 125400, "text": "Action items confirmed"},
                            ]
                        }
                    ]
                },
            )
        return httpx.Response(404)

    cfg = Settings(
        _env_file=None,
        asr_mode="dashscope",
        asr_base_url="https://dashscope.example/api/v1",
        asr_api_key="ds-secret",
        asr_model="paraformer-v2",
        asr_poll_interval_s=0.001,
        asr_timeout_s=5.0,
    )
    client = AsrClient(cfg, transport=httpx.MockTransport(_dashscope_handler))
    result = await client.parse_media(
        "meeting.m4a",
        _M4A_BYTES,
        media_type="audio/mp4",
        modality=AttachmentModality.AUDIO,
    )
    assert poll_calls == 2
    assert result.parser_provider == "asr:dashscope"
    assert result.usage_operation == UsageOperation.ASR
    assert result.text == "[00:00] Opening remarks\n[02:05] Action items confirmed"

    # Video without system ffmpeg -> clear InvalidInputError (zero hard ffmpeg dep)
    monkeypatch.setattr("memohub.core.multimodal_parsers.shutil.which", lambda _: None)
    with pytest.raises(InvalidInputError, match="ffmpeg"):
        await client.parse_media(
            "demo.mp4",
            _MP4_BYTES,
            media_type="video/mp4",
            modality=AttachmentModality.VIDEO,
        )

    # Video WITH mocked ffmpeg extracts WAV and transcribes cleanly
    ffmpeg_invocations: list[tuple[Any, ...]] = []

    class _FakeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_exec(*args: Any, **kwargs: Any) -> _FakeProc:
        del kwargs
        ffmpeg_invocations.append(args)
        out_path = Path(str(args[-1]))
        out_path.write_bytes(_WAV_BYTES)
        return _FakeProc()

    monkeypatch.setattr("memohub.core.multimodal_parsers.shutil.which", lambda _: "/usr/bin/ffmpeg")
    monkeypatch.setattr(
        "memohub.core.multimodal_parsers.asyncio.create_subprocess_exec", _fake_exec
    )
    poll_calls = 0
    vid_res = await client.parse_media(
        "demo.mp4",
        _MP4_BYTES,
        media_type="video/mp4",
        modality=AttachmentModality.VIDEO,
    )
    assert len(ffmpeg_invocations) == 1
    assert "-vn" in ffmpeg_invocations[0]
    assert vid_res.modality == AttachmentModality.VIDEO
    assert vid_res.metadata["ffmpeg_extracted"] is True
    assert "[02:05] Action items confirmed" in vid_res.text
    await client.aclose()


# ---------------------------------------------------------------------------
# 7. MarkdownCodeParser & ParserRegistry
# ---------------------------------------------------------------------------


def test_markdown_code_parser_markdown_python_ast_ts_go() -> None:
    parser = MarkdownCodeParser()

    # Markdown with fenced code block containing fake heading
    md_src = (
        b"# Architecture\n"
        b"Intro text.\n"
        b"```python\n"
        b"# not a markdown heading\n"
        b"```\n"
        b"## Storage Layer\n"
        b"PG16 + FORCE RLS.\n"
    )
    md_res = parser.parse("DESIGN.md", md_src, media_type="text/markdown")
    assert md_res.usage_operation is None
    assert md_res.parser_provider == "markdown_code"
    assert md_res.modality == AttachmentModality.DOCUMENT
    headings = md_res.metadata["headings"]
    assert [(h["line"], h["level"], h["title"]) for h in headings] == [
        (1, 1, "Architecture"),
        (6, 2, "Storage Layer"),
    ]
    assert "- L1: # Architecture" in md_res.text
    assert "- L6: ## Storage Layer" in md_res.text
    assert "L7: PG16 + FORCE RLS." in md_res.text

    # Python AST extraction (class + method + async def)
    py_src = (
        b"class MemoryService:\n"
        b"    def sync_helper(self) -> int:\n"
        b"        return 1\n\n"
        b"    async def ingest(self, data: bytes) -> None:\n"
        b"        pass\n\n"
        b"def top_level() -> str:\n"
        b"    return 'ok'\n"
    )
    py_res = parser.parse("service.py", py_src, media_type="text/x-python")
    assert py_res.usage_operation is None
    py_syms = [(s["kind"], s["name"], s["line"]) for s in py_res.metadata["symbols"]]
    assert py_syms == [
        ("class", "MemoryService", 1),
        ("def", "MemoryService.sync_helper", 2),
        ("async def", "MemoryService.ingest", 5),
        ("def", "top_level", 8),
    ]
    assert "- L5: async def MemoryService.ingest" in py_res.text

    # Python SyntaxError falls back gracefully to regex symbols
    broken_py = parser.parse(
        "partial.py", b"def broken_fn(:\n    pass\n", media_type="text/x-python"
    )
    assert broken_py.metadata.get("ast_fallback") is True
    assert broken_py.metadata["symbols"][0]["name"] == "broken_fn"

    # TypeScript symbol skeleton
    ts_src = (
        b"export interface AttachmentMeta { id: string; }\n"
        b"export async function uploadAttachment(file: Blob) { return file; }\n"
        b"export const formatBytes = (n: number) => `${n}B`;\n"
    )
    ts_res = parser.parse("upload.ts", ts_src, media_type="text/typescript")
    ts_syms = [(s["kind"], s["name"], s["line"]) for s in ts_res.metadata["symbols"]]
    assert ts_syms == [
        ("interface", "AttachmentMeta", 1),
        ("function", "uploadAttachment", 2),
        ("const", "formatBytes", 3),
    ]

    # Go, Rust, SQL, JSON, YAML deterministic outlines
    go_src = (
        b"package storage\n"
        b"type BlobStore struct {}\n"
        b"func (s *BlobStore) Put(id string) error { return nil }\n"
        b"func NewStore() *BlobStore { return &BlobStore{} }\n"
    )
    go_res = parser.parse("store.go", go_src, media_type="text/x-go")
    go_syms = [(s["kind"], s["name"], s["line"]) for s in go_res.metadata["symbols"]]
    assert go_syms == [
        ("type", "BlobStore", 2),
        ("func", "Put", 3),
        ("func", "NewStore", 4),
    ]

    rs_res = parser.parse(
        "lib.rs",
        b"pub struct Vault {}\npub async fn unlock() {}\n",
        media_type="text/x-rust",
    )
    assert [(s["kind"], s["name"]) for s in rs_res.metadata["symbols"]] == [
        ("struct", "Vault"),
        ("fn", "unlock"),
    ]
    sql_res = parser.parse(
        "011.sql",
        b"CREATE TABLE IF NOT EXISTS memory_attachments (id TEXT);\n",
        media_type="application/sql",
    )
    assert sql_res.metadata["symbols"][0]["name"] == "memory_attachments"
    json_res = parser.parse(
        "cfg.json", b'{"mode": "team", "port": 8765}', media_type="application/json"
    )
    assert json_res.metadata["top_level_keys"] == ["mode", "port"]
    yaml_res = parser.parse(
        "cfg.yaml", b"mode: team\nport: 8765\n", media_type="application/x-yaml"
    )
    assert yaml_res.metadata["top_level_keys"] == ["mode", "port"]


async def test_parser_registry_routes_all_modalities() -> None:
    async def _router_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "model": "vlm-test",
                    "choices": [{"message": {"content": "VLM image summary"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                },
            )
        if url.endswith("/file_parse"):
            return httpx.Response(200, json={"markdown": "# Parsed PDF"})
        if url.endswith("/audio/transcriptions"):
            return httpx.Response(
                200,
                json={"segments": [{"start": 12.0, "text": "Hello from audio"}]},
            )
        return httpx.Response(404)

    cfg = Settings(
        _env_file=None,
        vlm_base_url="https://vlm.test/v1",
        vlm_api_key="k-vlm",
        vlm_model="vlm-test",
        mineru_mode="self_hosted",
        mineru_base_url="http://127.0.0.1:8000",
        asr_mode="openai",
        asr_base_url="https://asr.test/v1",
        asr_api_key="k-asr",
        asr_model="whisper-1",
    )
    registry = ParserRegistry(cfg=cfg, transport=httpx.MockTransport(_router_handler))
    try:
        r_img = await registry.parse(
            "ui.png", _PNG_BYTES, media_type="image/png", modality=AttachmentModality.IMAGE
        )
        assert r_img.parser_provider == "vlm"
        assert r_img.usage_operation == UsageOperation.VLM

        r_pdf = await registry.parse(
            "guide.pdf",
            _PDF_BYTES,
            media_type="application/pdf",
            modality=AttachmentModality.DOCUMENT,
        )
        assert r_pdf.parser_provider == "mineru:self_hosted"
        assert r_pdf.usage_operation == UsageOperation.PARSE

        r_md = await registry.parse(
            "notes.md",
            b"# Notes\nLine 2\n",
            media_type="text/markdown",
            modality=AttachmentModality.DOCUMENT,
        )
        assert r_md.parser_provider == "markdown_code"
        assert r_md.usage_operation is None

        r_aud = await registry.parse(
            "clip.mp3",
            _MP3_ID3_BYTES,
            media_type="audio/mpeg",
            modality=AttachmentModality.AUDIO,
        )
        assert r_aud.parser_provider == "asr:openai"
        assert r_aud.usage_operation == UsageOperation.ASR
        assert r_aud.text == "[00:12] Hello from audio"
    finally:
        await registry.aclose()


async def test_remote_download_ssrf_task_id_injection_and_zip_bomb_guards() -> None:
    """P1 #4 regressions: reject SSRF result/transcript URLs, unsafe task_id, and zip bombs."""
    from memohub.core.multimodal_parsers import (
        _extract_markdown_from_zip_bytes,
        _sanitize_task_id,
        _validate_remote_download_url,
    )
    from memohub.exceptions import UpstreamParserError

    # 1. SSRF URL rejections (including single-label Docker/K8s hostnames & malformed ports)
    for bad_url in (
        "http://169.254.169.254/latest/meta-data",
        "http://127.0.0.1:8765/health",
        "http://10.0.0.1/secret.md",
        "http://localhost/admin",
        "http://redis:6379/",
        "http://example.com:notaport/file.md",
        "file:///etc/passwd",
        "https://user:pass@cdn.example.com/result.md",
    ):
        with pytest.raises(UpstreamParserError):
            _validate_remote_download_url(
                bad_url,
                allowed_base_url="https://mineru.example.com/api/v4",
                label="test",
            )

    # 1b. Streaming 502 response raises UpstreamParserError (NOT httpx.ResponseNotRead)
    from memohub.core.multimodal_parsers import _bounded_get_response

    class _StreamingErrorBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"gateway error secret-tok-999"

        async def aclose(self) -> None:
            return None

    def _stream_502(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(502, stream=_StreamingErrorBody())

    async with httpx.AsyncClient(transport=httpx.MockTransport(_stream_502)) as stream_client:
        with pytest.raises(UpstreamParserError) as exc_info:
            await _bounded_get_response(
                stream_client,
                "https://cdn.example.com/out.zip",
                api_key="secret-tok-999",
                label="MinerU result",
            )
        assert "HTTP 502" in str(exc_info.value)
        assert "secret-tok-999" not in str(exc_info.value)

    # Same host as configured base_url (e.g. self-hosted local) or public HTTPS host allowed
    assert (
        _validate_remote_download_url(
            "https://cdn.example.com/result.zip",
            allowed_base_url="https://mineru.example.com/api/v4",
            label="test",
        )
        == "https://cdn.example.com/result.zip"
    )
    assert (
        _validate_remote_download_url(
            "http://127.0.0.1:8000/files/result.md",
            allowed_base_url="http://127.0.0.1:8000",
            label="test",
        )
        == "http://127.0.0.1:8000/files/result.md"
    )

    # 2. Unsafe task_id rejections
    for bad_tid in ("../admin", "a/b", "a\\b", "has space", ""):
        with pytest.raises(UpstreamParserError):
            _sanitize_task_id(bad_tid, label="test")
    assert _sanitize_task_id("task_123-ok.v1", label="test") == "task_123-ok.v1"

    # 3. Zip-bomb cap enforcement
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("huge.md", "A" * 4096)
    with pytest.raises(UpstreamParserError, match="safety ceiling"):
        _extract_markdown_from_zip_bytes(buf.getvalue(), max_uncompressed_bytes=1024)

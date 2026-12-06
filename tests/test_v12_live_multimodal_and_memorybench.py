"""Offline parser production-flow tests + @pytest.mark.live multimodal & MemoryBench tests."""

from __future__ import annotations

import io
import json
import math
import os
import re
import struct
import zipfile
import zlib
from pathlib import Path

import httpx
import pytest

from memohub.config import Settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.kms import LocalMasterKeyProvider
from memohub.core.llm_router import ModelRouter
from memohub.core.multimodal_parsers import AsrClient, MinerUClient, ParserRegistry
from memohub.core.quota_cost import capture_model_usage
from memohub.core.uri_projector import UriProjector
from memohub.eval_memorybench import run_memorybench
from memohub.exceptions import UpstreamParserError
from memohub.models import (
    AttachmentModality,
    AttachmentParseStatus,
    RequestContext,
    UsageOperation,
    Visibility,
)
from memohub.storage.sqlite_repo import SqliteRepository

_PDF_BYTES = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< >>\n%%EOF\n"
_WAV_BYTES = (
    struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + 320,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        16000,
        32000,
        2,
        16,
        b"data",
        320,
    )
    + (b"\x00\x00" * 160)
)


def _make_zip_with_markdown(md_text: str, member_name: str = "paper/full.md") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(member_name, md_text)
    return buf.getvalue()


def _make_valid_rgb_png(width: int = 64, height: int = 64) -> bytes:
    """Create a valid uncompressed-safe RGB PNG image using Python stdlib only."""

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # filter type 0
        for x in range(width):
            # High-contrast geometric pattern accepted by all cloud VLMs
            if (x // 8 + y // 8) % 2 == 0:
                raw_rows.extend((32, 96, 192))
            else:
                raw_rows.extend((240, 244, 248))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _make_readable_single_page_pdf(line_text: str = "MemoHub v1.2 Live Verification") -> bytes:
    """Build a minimal valid single-page PDF 1.4 containing real Helvetica text."""
    escaped = line_text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 18 Tf 72 720 Td ({escaped}) Tj ET\n".encode("ascii")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"endstream\nendobj\n"
        ),
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        (
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(out)


def _make_sine_wav_bytes(duration_s: float = 1.0, sample_rate: int = 16000) -> bytes:
    """Create a valid 16-bit mono PCM WAV clip."""
    num_samples = int(duration_s * sample_rate)
    samples = bytearray()
    for idx in range(num_samples):
        val = int(4000 * math.sin(2.0 * math.pi * 440.0 * idx / sample_rate))
        samples.extend(struct.pack("<h", val))
    byte_rate = sample_rate * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(samples),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        sample_rate,
        byte_rate,
        2,
        16,
        b"data",
        len(samples),
    )
    return header + bytes(samples)


def _live_mode_requested(request: pytest.FixtureRequest) -> bool:
    if os.getenv("MEMOHUB_RUN_LIVE") == "1":
        return True
    markexpr = str(getattr(request.config.option, "markexpr", "") or "").strip()
    if not markexpr:
        return False
    if re.search(r"\bnot\s+live\b", markexpr):
        return False
    return bool(re.search(r"\blive\b", markexpr))


# =============================================================================
# Part 1: Offline Deterministic Unit Tests for v1.2-M4 Hardened Parser Flows
# =============================================================================


async def test_mineru_cloud_v4_batch_presigned_put_poll_and_zip_extraction() -> None:
    """MinerU cloud_v4 uses /file-urls/batch -> presigned PUT (no Auth header) -> poll -> ZIP."""
    secret_key = "mineru-batch-secret-token-999"
    zip_bytes = _make_zip_with_markdown(
        "# MinerU Cloud v4 Batch Report\n\n| Feature | Status |\n| --- | --- |\n| RLS | Enabled |\n"
    )
    calls: list[tuple[str, str]] = []
    poll_count = 0
    put_headers_seen: dict[str, str] = {}
    put_body_seen = b""

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count, put_headers_seen, put_body_seen
        url = str(request.url)
        calls.append((request.method, url))

        if request.method == "POST" and url == "https://mineru.example/api/v4/file-urls/batch":
            assert request.headers.get("authorization") == f"Bearer {secret_key}"
            body = json.loads(request.content.decode("utf-8"))
            assert body["enable_formula"] is True
            assert body["enable_table"] is True
            assert body["files"] == [{"name": "whitepaper.pdf", "is_ocr": True}]
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "batch_id": "batch_v4_777",
                        "file_urls": [
                            "https://oss.mineru.example/presigned/batch_v4_777.pdf?X-Amz-Signature=abc"
                        ],
                    },
                },
            )

        if (
            request.method == "PUT"
            and url
            == "https://oss.mineru.example/presigned/batch_v4_777.pdf?X-Amz-Signature=abc"
        ):
            put_headers_seen = {k.lower(): v for k, v in request.headers.items()}
            put_body_seen = bytes(request.content)
            # Presigned OSS/S3 PUT MUST NEVER leak the MinerU Bearer token!
            assert "authorization" not in put_headers_seen
            return httpx.Response(200, text="OK")

        if (
            request.method == "GET"
            and url == "https://mineru.example/api/v4/extract-results/batch/batch_v4_777"
        ):
            assert request.headers.get("authorization") == f"Bearer {secret_key}"
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(
                    200,
                    json={"code": 0, "data": {"extract_result": [{"state": "running"}]}},
                )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {
                                "state": "done",
                                "full_zip_url": "https://cdn.mineru.example/out/batch_v4_777.zip",
                            }
                        ]
                    },
                    "usage": {
                        "prompt_tokens": 220,
                        "completion_tokens": 90,
                        "total_tokens": 310,
                    },
                },
            )

        if request.method == "GET" and url == "https://cdn.mineru.example/out/batch_v4_777.zip":
            return httpx.Response(200, content=zip_bytes)

        return httpx.Response(404, text=f"Unexpected path {url}")

    cfg = Settings(
        _env_file=None,
        mineru_mode="cloud_v4",
        mineru_base_url="https://mineru.example/api/v4",
        mineru_api_key=secret_key,
        mineru_poll_interval_s=0.001,
        mineru_timeout_s=5.0,
    )
    client = MinerUClient(cfg, transport=httpx.MockTransport(_handler))
    try:
        with capture_model_usage() as captured:
            result = await client.parse_document("whitepaper.pdf", _PDF_BYTES)
    finally:
        await client.aclose()

    assert poll_count == 2
    assert put_body_seen == _PDF_BYTES
    assert "authorization" not in put_headers_seen
    assert result.parser_provider == "mineru:cloud_v4"
    assert result.usage_operation == UsageOperation.PARSE
    assert result.modality == AttachmentModality.DOCUMENT
    assert "# MinerU Cloud v4 Batch Report" in result.text
    assert "| RLS | Enabled |" in result.text
    assert result.metadata["batch_id"] == "batch_v4_777"
    assert result.metadata["polls"] == 2
    assert len(captured) == 1
    assert captured[0].total_tokens == 310


@pytest.mark.parametrize(
    "bad_upload_url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://100.100.100.200/latest/meta-data/",
        "http://127.0.0.1:8080/internal-upload",
        "http://127.1/x",
        "http://0177.0.0.1/x",
        "http://localhost/upload",
        "http://10.0.0.5/bucket/file.pdf",
        "file:///etc/passwd",
        "https://user:pass@oss.mineru.example/file.pdf",
    ],
)
async def test_mineru_cloud_v4_batch_rejects_ssrf_presigned_upload_urls(
    bad_upload_url: str,
) -> None:
    """MinerU cloud_v4 rejects SSRF/internal/userinfo presigned PUT URLs before sending bytes."""
    put_called = False

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal put_called
        if request.method == "POST" and request.url.path.endswith("/file-urls/batch"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "batch_id": "batch_ssrf_1",
                        "file_urls": [bad_upload_url],
                    },
                },
            )
        if request.method == "PUT":
            put_called = True
        return httpx.Response(500)

    cfg = Settings(
        _env_file=None,
        mineru_mode="cloud_v4",
        mineru_base_url="https://mineru.example/api/v4",
        mineru_api_key="mineru-ssrf-test-key",
        mineru_poll_interval_s=0.001,
    )
    client = MinerUClient(cfg, transport=httpx.MockTransport(_handler))
    try:
        with pytest.raises(UpstreamParserError):
            await client.parse_document("ssrf.pdf", _PDF_BYTES)
    finally:
        await client.aclose()
    assert put_called is False


@pytest.mark.parametrize("bad_code", [-60005, False])
async def test_mineru_cloud_v4_batch_poll_fails_fast_on_nonzero_api_code(
    bad_code: int | bool,
) -> None:
    """MinerU cloud_v4 batch poll fails fast on HTTP 200 payloads with non-zero or bool code."""
    poll_count = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        if request.method == "POST" and request.url.path.endswith("/file-urls/batch"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "batch_id": "batch_err_code",
                        "file_urls": ["https://oss.mineru.example/upload/doc.pdf?sig=ok"],
                    },
                },
            )
        if request.method == "PUT":
            return httpx.Response(200)
        if request.method == "GET" and request.url.path.endswith(
            "/extract-results/batch/batch_err_code"
        ):
            poll_count += 1
            return httpx.Response(200, json={"code": bad_code, "msg": "batch token expired"})
        return httpx.Response(404)

    cfg = Settings(
        _env_file=None,
        mineru_mode="cloud_v4",
        mineru_base_url="https://mineru.example/api/v4",
        mineru_api_key="mineru-poll-code-secret",
        mineru_poll_interval_s=0.001,
        mineru_timeout_s=5.0,
    )
    client = MinerUClient(cfg, transport=httpx.MockTransport(_handler))
    try:
        with pytest.raises(UpstreamParserError, match="poll rejected"):
            await client.parse_document("err.pdf", _PDF_BYTES)
    finally:
        await client.aclose()
    assert poll_count == 1


async def test_mineru_cloud_v4_batch_put_transport_error_redacts_presigned_query() -> None:
    """Presigned PUT transport errors must not echo query signature parameters."""
    secret_sig = "X-Amz-Signature=very-secret-presigned-signature-999"

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/file-urls/batch"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "batch_id": "batch_put_err",
                        "file_urls": [f"https://oss.mineru.example/upload/doc.pdf?{secret_sig}"],
                    },
                },
            )
        if request.method == "PUT":
            raise httpx.ConnectError(
                f"TLS failure connecting to https://oss.mineru.example/upload/doc.pdf?{secret_sig}"
            )
        return httpx.Response(404)

    cfg = Settings(
        _env_file=None,
        mineru_mode="cloud_v4",
        mineru_base_url="https://mineru.example/api/v4",
        mineru_api_key="mineru-put-secret",
        mineru_poll_interval_s=0.001,
    )
    client = MinerUClient(cfg, transport=httpx.MockTransport(_handler))
    try:
        with pytest.raises(UpstreamParserError) as exc_info:
            await client.parse_document("put_fail.pdf", _PDF_BYTES)
    finally:
        await client.aclose()
    msg = str(exc_info.value)
    assert "ConnectError" in msg
    assert "https://oss.mineru.example/upload/doc.pdf" in msg
    assert secret_sig not in msg
    assert "very-secret-presigned-signature-999" not in msg


@pytest.mark.parametrize("batch_status", [404, 405])
async def test_mineru_cloud_v4_falls_back_to_extract_task_on_404_or_405(
    batch_status: int,
) -> None:
    """When /file-urls/batch returns 404/405, MinerUClient falls back cleanly to /extract/task."""
    seen_paths: list[str] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen_paths.append(f"{request.method} {path}")
        if request.method == "POST" and path.endswith("/file-urls/batch"):
            return httpx.Response(batch_status, json={"detail": "Not supported"})
        if request.method == "POST" and path.endswith("/extract/task"):
            return httpx.Response(200, json={"code": 0, "data": {"task_id": "fallback_task_99"}})
        if request.method == "GET" and path.endswith("/extract/task/fallback_task_99"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "state": "done",
                        "markdown": "# Legacy Extract Task\n\nFallback succeeded cleanly.",
                    },
                },
            )
        return httpx.Response(404)

    cfg = Settings(
        _env_file=None,
        mineru_mode="cloud_v4",
        mineru_base_url="https://mineru.example/api/v4",
        mineru_api_key="mineru-fallback-key",
        mineru_poll_interval_s=0.001,
    )
    client = MinerUClient(cfg, transport=httpx.MockTransport(_handler))
    try:
        result = await client.parse_document("legacy.pdf", _PDF_BYTES)
    finally:
        await client.aclose()

    assert result.parser_provider == "mineru:cloud_v4"
    assert "Fallback succeeded cleanly." in result.text
    assert result.metadata["task_id"] == "fallback_task_99"
    assert seen_paths == [
        "POST /api/v4/file-urls/batch",
        "POST /api/v4/extract/task",
        "GET /api/v4/extract/task/fallback_task_99",
    ]


@pytest.mark.parametrize("reject_status", [400, 422])
async def test_asr_openai_verbose_json_error_retries_once_with_json(
    reject_status: int,
) -> None:
    """AsrClient openai mode retries exactly once with response_format=json on 400/422."""
    attempts: list[bytes] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/audio/transcriptions"
        body_bytes = bytes(request.content)
        attempts.append(body_bytes)
        if len(attempts) == 1:
            assert b"verbose_json" in body_bytes
            return httpx.Response(
                reject_status,
                json={"error": {"message": "response_format is invalid for this model"}},
            )
        assert b"verbose_json" not in body_bytes
        assert b'name="response_format"\r\n\r\njson' in body_bytes
        return httpx.Response(
            200,
            json={
                "text": "StepFun ASR fallback transcription succeeded.",
                "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
            },
        )

    cfg = Settings(
        _env_file=None,
        asr_mode="openai",
        asr_base_url="https://asr.example/v1",
        asr_api_key="asr-stepfun-test-key",
        asr_model="step-asr",
    )
    client = AsrClient(cfg, transport=httpx.MockTransport(_handler))
    try:
        with capture_model_usage() as captured:
            res = await client.parse_media(
                "standup.wav",
                _WAV_BYTES,
                media_type="audio/wav",
                modality=AttachmentModality.AUDIO,
            )
    finally:
        await client.aclose()

    assert len(attempts) == 2
    assert res.parser_provider == "asr:openai"
    assert res.usage_operation == UsageOperation.ASR
    assert res.text == "StepFun ASR fallback transcription succeeded."
    assert len(captured) == 1
    assert captured[0].total_tokens == 42


async def test_asr_openai_non_response_format_400_does_not_retry() -> None:
    """Unrelated HTTP 400 errors fail fast without spurious retry."""
    call_count = 0

    async def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(400, json={"error": {"message": "audio file corrupted"}})

    cfg = Settings(
        _env_file=None,
        asr_mode="openai",
        asr_base_url="https://asr.example/v1",
        asr_api_key="asr-fail-fast-key",
        asr_model="step-asr",
    )
    client = AsrClient(cfg, transport=httpx.MockTransport(_handler))
    try:
        with pytest.raises(UpstreamParserError, match="HTTP 400"):
            await client.parse_media(
                "bad.wav",
                _WAV_BYTES,
                media_type="audio/wav",
                modality=AttachmentModality.AUDIO,
            )
    finally:
        await client.aclose()
    assert call_count == 1


# =============================================================================
# Part 2: @pytest.mark.live Real Multimodal & MemoryBench Integration Tests
# =============================================================================


@pytest.mark.live
async def test_live_vlm_encrypted_attachment_and_usage_ledger(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> None:
    """Live VLM: encrypted PNG ingest, real VLM parsing, usage ledger, and /content roundtrip."""
    if not _live_mode_requested(request):
        pytest.skip("Pass `-m live` or set MEMOHUB_RUN_LIVE=1 to execute live VLM tests.")
    base_cfg = Settings()
    if (
        not base_cfg.vlm_api_key.strip()
        or not base_cfg.llm_api_key.strip()
        or not base_cfg.embedding_api_key.strip()
    ):
        pytest.skip("MEMOHUB_VLM_API_KEY / LLM / EMBEDDING keys not configured in .env.")

    master_hex = os.urandom(32).hex()
    run_cfg = Settings(
        _env_file=None,
        mode="personal",
        sqlite_path=str(tmp_path / "live_vlm.db"),
        md_export_dir=str(tmp_path / "md"),
        attachment_dir=str(tmp_path / "attachments"),
        enable_md_projection=False,
        embedding_dim=base_cfg.embedding_dim,
        llm_base_url=base_cfg.llm_base_url,
        llm_api_key=base_cfg.llm_api_key,
        llm_model=base_cfg.llm_model,
        embedding_base_url=base_cfg.embedding_base_url,
        embedding_api_key=base_cfg.embedding_api_key,
        embedding_model=base_cfg.embedding_model,
        vlm_base_url=base_cfg.vlm_base_url,
        vlm_api_key=base_cfg.vlm_api_key,
        vlm_model=base_cfg.vlm_model,
        vlm_timeout_s=base_cfg.vlm_timeout_s,
        kms_master_key=master_hex,
    )
    repo = SqliteRepository(run_cfg.sqlite_path, embedding_dim=run_cfg.embedding_dim)
    await repo.init_schema()
    engine = MemoHubEngine(
        cfg=run_cfg,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=True),
        router=ModelRouter(run_cfg),
        projector=UriProjector(run_cfg.md_export_dir, enable_local_md=False),
        kms=LocalMasterKeyProvider(master_hex, kek_id="live-kek"),
        parser_registry=ParserRegistry(cfg=run_cfg),
    )
    try:
        ctx = RequestContext(
            tenant_id="live_v12", user_id="live_owner", agent_id="pytest", roles=["owner", "admin"]
        )
        png_bytes = _make_valid_rgb_png(64, 64)
        res = await engine.ingest_attachment(
            ctx,
            "personal:live_owner",
            filename="live_pattern.png",
            content=png_bytes,
            declared_media_type="image/png",
            visibility=Visibility.PRIVATE,
            ingest_mode="rag_only",
            parse_mode="sync",
        )
        att = res.attachment
        assert att.parse_status == AttachmentParseStatus.DONE
        assert att.parser_provider == "vlm"
        assert att.encrypted is True
        assert att.extracted_text.strip()
        assert base_cfg.vlm_api_key.strip() not in att.extracted_text

        loaded = await engine.get_attachment_content(ctx, att.id)
        assert loaded is not None
        assert loaded[1] == png_bytes

        usage = await engine.get_tenant_usage(ctx, "live_v12", operation=UsageOperation.VLM)
        assert usage.total_calls >= 1
    finally:
        await engine.stop()
        await engine.aclose()
        await repo.close()


@pytest.mark.live
async def test_live_mineru_cloud_v4_pdf_parse(request: pytest.FixtureRequest) -> None:
    """Live MinerU Cloud v4 test: real PDF batch upload, poll, ZIP extraction, zero secret leak."""
    if not _live_mode_requested(request):
        pytest.skip("Pass `-m live` or set MEMOHUB_RUN_LIVE=1 to execute live MinerU tests.")
    cfg = Settings()
    if cfg.mineru_mode == "cloud_v4" and not cfg.mineru_api_key.strip():
        pytest.skip("MEMOHUB_MINERU_API_KEY not configured in .env.")

    pdf_bytes = _make_readable_single_page_pdf("MemoHub v1.2 Live Verification")
    client = MinerUClient(cfg)
    try:
        result = await client.parse_document("live_verification.pdf", pdf_bytes)
    finally:
        await client.aclose()

    assert result.parser_provider.startswith("mineru:")
    assert result.usage_operation == UsageOperation.PARSE
    assert result.text.strip()
    if cfg.mineru_api_key.strip():
        assert cfg.mineru_api_key.strip() not in result.text


@pytest.mark.live
async def test_live_asr_audio_transcription(request: pytest.FixtureRequest) -> None:
    """Live ASR test: real audio transcription via configured OpenAI/StepFun or DashScope ASR."""
    if not _live_mode_requested(request):
        pytest.skip("Pass `-m live` or set MEMOHUB_RUN_LIVE=1 to execute live ASR tests.")
    cfg = Settings()
    if not cfg.asr_api_key.strip():
        pytest.skip("MEMOHUB_ASR_API_KEY not configured in .env.")

    custom_audio = os.getenv("MEMOHUB_LIVE_AUDIO_PATH", "").strip()
    if custom_audio and Path(custom_audio).is_file():
        audio_path = Path(custom_audio)
        audio_bytes = audio_path.read_bytes()
        filename = audio_path.name
        media_type = "audio/mpeg" if audio_path.suffix.lower() == ".mp3" else "audio/wav"
    else:
        audio_bytes = _make_sine_wav_bytes(duration_s=1.0)
        filename = "live_probe.wav"
        media_type = "audio/wav"

    client = AsrClient(cfg)
    try:
        try:
            result = await client.parse_media(
                filename,
                audio_bytes,
                media_type=media_type,
                modality=AttachmentModality.AUDIO,
            )
        except UpstreamParserError as exc:
            # A pure synthetic sine clip has no spoken words; accept clean empty-transcript response
            if not custom_audio and "empty transcript" in str(exc).lower():
                assert cfg.asr_api_key.strip() not in str(exc)
                return
            raise
    finally:
        await client.aclose()

    assert result.parser_provider.startswith("asr:")
    assert result.usage_operation == UsageOperation.ASR
    assert cfg.asr_api_key.strip() not in result.text


@pytest.mark.live
async def test_live_memorybench_longmemeval_and_locomo(request: pytest.FixtureRequest) -> None:
    """Live MemoryBench test: LongMemEval-S and LoCoMo through real LLM + Embedding router."""
    if not _live_mode_requested(request):
        pytest.skip("Pass `-m live` or set MEMOHUB_RUN_LIVE=1 to execute live MemoryBench tests.")
    cfg = Settings()
    if not cfg.llm_api_key.strip() or not cfg.embedding_api_key.strip():
        pytest.skip("MEMOHUB_LLM_API_KEY and MEMOHUB_EMBEDDING_API_KEY are required in .env.")

    lme = await run_memorybench("longmemeval", live=True, cfg=cfg)
    assert lme.mode == "live"
    assert lme.total_questions == 3
    assert lme.correct_questions >= 2
    assert lme.accuracy >= 0.66
    assert lme.recall_p95_ms < 5000.0

    locomo = await run_memorybench("locomo", live=True, cfg=cfg)
    assert locomo.mode == "live"
    assert locomo.total_questions == 2
    assert locomo.correct_questions >= 1
    assert locomo.accuracy >= 0.5
    assert locomo.recall_p95_ms < 5000.0

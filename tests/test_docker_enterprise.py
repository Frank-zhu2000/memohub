"""TDD tests for Compose enterprise profile, pure-HTTP `memohub archive`, and `doctor` redaction."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from memohub import cli
from memohub.config import Settings

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"


def _isolate_enterprise_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    **overrides: str,
) -> None:
    """Isolate working dir from local .env and clear enterprise MEMOHUB_* env vars."""
    monkeypatch.chdir(tmp_path)
    defaults: dict[str, str] = {
        "MEMOHUB_MODE": "personal",
        "MEMOHUB_HOST": "127.0.0.1",
        "MEMOHUB_PORT": "8765",
        "MEMOHUB_SQLITE_PATH": str(tmp_path / "data" / "memohub.db"),
        "MEMOHUB_MD_EXPORT_DIR": str(tmp_path / "data" / "markdown_view"),
        "MEMOHUB_ENABLE_MD_PROJECTION": "true",
        "MEMOHUB_LLM_API_KEY": "sk-test-llm-key",
        "MEMOHUB_EMBEDDING_API_KEY": "sk-test-emb-key",
        "MEMOHUB_API_KEY": "",
        "MEMOHUB_POSTGRES_DSN": "postgresql://memohub:pg-secret@127.0.0.1:5432/memohub",
        "MEMOHUB_ENABLE_REDIS": "false",
        "MEMOHUB_REDIS_URL": "",
        "MEMOHUB_KMS_PROVIDER": "local",
        "MEMOHUB_KMS_MASTER_KEY": "",
        "MEMOHUB_KMS_KEY_ID": "master-v1",
        "MEMOHUB_KMS_HTTP_URL": "",
        "MEMOHUB_KMS_HTTP_TOKEN": "",
        "MEMOHUB_ENABLE_ARCHIVE": "false",
        "MEMOHUB_ARCHIVE_S3_ENDPOINT": "",
        "MEMOHUB_ARCHIVE_S3_REGION": "us-east-1",
        "MEMOHUB_ARCHIVE_S3_BUCKET": "",
        "MEMOHUB_ARCHIVE_S3_ACCESS_KEY": "",
        "MEMOHUB_ARCHIVE_S3_SECRET_KEY": "",
        "MEMOHUB_ERASURE_CERT_SIGNING_KEY": "",
    }
    defaults.update(overrides)
    for key, val in defaults.items():
        monkeypatch.setenv(key, val)


def test_docker_compose_enterprise_profile_redis_and_minio_named_volumes() -> None:
    """Verify Compose declares enterprise profile redis + minio with named volumes & loopback."""
    raw = COMPOSE_PATH.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    assert isinstance(doc, dict)

    top_volumes = doc.get("volumes", {})
    for vol_name in ("memohub_pgdata", "memohub_redisdata", "memohub_miniodata"):
        assert vol_name in top_volumes, f"Missing top-level named volume {vol_name}"

    services = doc.get("services", {})
    assert "redis" in services
    assert "minio" in services

    redis_svc = services["redis"]
    assert redis_svc["image"] == "redis:7-alpine"
    assert redis_svc["profiles"] == ["enterprise"]
    assert redis_svc["restart"] == "unless-stopped"
    assert redis_svc["command"] == ["redis-server", "--appendonly", "yes"]
    assert "127.0.0.1:${MEMOHUB_REDIS_PORT:-6379}:6379" in redis_svc["ports"]
    assert redis_svc["volumes"] == ["memohub_redisdata:/data"]
    hc_cmd = " ".join(redis_svc["healthcheck"]["test"])
    assert "redis-cli" in hc_cmd and "ping" in hc_cmd

    minio_svc = services["minio"]
    assert minio_svc["image"] == "minio/minio:latest"
    assert minio_svc["profiles"] == ["enterprise"]
    assert minio_svc["restart"] == "unless-stopped"
    assert minio_svc["command"] == ["server", "/data", "--console-address", ":9001"]
    minio_env = minio_svc["environment"]
    assert minio_env["MINIO_ROOT_USER"] == "${MEMOHUB_MINIO_ROOT_USER:-minioadmin}"
    assert minio_env["MINIO_ROOT_PASSWORD"] == "${MEMOHUB_MINIO_ROOT_PASSWORD:-minioadmin123}"
    assert "127.0.0.1:${MEMOHUB_MINIO_PORT:-9000}:9000" in minio_svc["ports"]
    assert "127.0.0.1:${MEMOHUB_MINIO_CONSOLE_PORT:-9001}:9001" in minio_svc["ports"]
    assert minio_svc["volumes"] == ["memohub_miniodata:/data"]

    api_env = services["memohub-api"]["environment"]
    assert (
        api_env["MEMOHUB_ERASURE_CERT_SIGNING_KEY"]
        == "${MEMOHUB_ERASURE_CERT_SIGNING_KEY:-}"
    )

    # Every service port binding defaults to 127.0.0.1 and every volume is a declared named volume
    allowed_volumes = set(top_volumes.keys())
    for svc_name, svc in services.items():
        for port_spec in svc.get("ports", []):
            assert str(port_spec).startswith("127.0.0.1:"), (
                f"Non-loopback port binding in {svc_name}: {port_spec}"
            )
        for vol in svc.get("volumes", []):
            src_part = vol.split(":", 1)[0] if isinstance(vol, str) else vol.get("source", "")
            assert src_part in allowed_volumes, f"Unexpected/host volume in {svc_name}: {vol}"


def test_cli_archive_pure_http_success_flags_error_redaction_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `memohub archive` thin HTTP client, CLI flags, redaction, and validation."""
    api_secret = "team-archive-bearer-secret-9988"
    kms_secret = "kms-master-ultra-secret-7766"
    s3_secret = "s3-archive-ultra-secret-5544"
    redis_pw = "redis-archive-secret-3322"
    _isolate_enterprise_env(
        monkeypatch,
        tmp_path,
        MEMOHUB_API_KEY=api_secret,
        MEMOHUB_KMS_MASTER_KEY=kms_secret,
        MEMOHUB_ARCHIVE_S3_SECRET_KEY=s3_secret,
        MEMOHUB_REDIS_URL=f"redis://:{redis_pw}@127.0.0.1:6379/0",
    )

    captured_requests: list[tuple[str, dict[str, str], dict[str, Any], float]] = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            (
                str(request.url),
                dict(request.headers),
                json.loads(request.content.decode("utf-8")),
                captured_timeouts[-1],
            )
        )
        return httpx.Response(
            200,
            json={
                "space_id": "team:eng",
                "archive_enabled": True,
                "scanned_sources": 5,
                "archived_count": 3,
                "skipped_count": 2,
                "archived_bytes": 4096,
            },
        )

    captured_timeouts: list[float] = []

    def _mock_client(_url: str, *, timeout: float = 60.0) -> httpx.Client:
        captured_timeouts.append(timeout)
        return httpx.Client(
            transport=httpx.MockTransport(_ok_handler),
            timeout=timeout,
            trust_env=False,
        )

    monkeypatch.setattr(cli, "_create_http_client", _mock_client)

    # 1. Explicit flags + --no-include-offloaded + --json
    rc_json = cli.main(
        [
            "archive",
            "--space",
            "team:eng",
            "--older-than-days",
            "7",
            "--no-include-offloaded",
            "--limit",
            "50",
            "--base-url",
            "http://127.0.0.1:8765/",
            "--api-key",
            api_secret,
            "--tenant-id",
            "t_ent",
            "--user-id",
            "alice",
            "--agent-id",
            "ops-bot",
            "--roles",
            "admin",
            "--timeout",
            "15",
            "--json",
        ]
    )
    assert rc_json == 0
    out_json = capsys.readouterr()
    for secret in (api_secret, kms_secret, s3_secret, redis_pw):
        assert secret not in (out_json.out + out_json.err)
    parsed = json.loads(out_json.out)
    assert parsed["space_id"] == "team:eng"
    assert parsed["archive_enabled"] is True
    assert parsed["archived_count"] == 3
    assert parsed["archived_bytes"] == 4096

    assert len(captured_requests) == 1
    req_url, req_headers, req_body, req_timeout = captured_requests[0]
    assert req_url == "http://127.0.0.1:8765/v1/spaces/team%3Aeng/archive"
    assert req_headers["authorization"] == f"Bearer {api_secret}"
    assert req_headers["x-tenant-id"] == "t_ent"
    assert req_headers["x-user-id"] == "alice"
    assert req_headers["x-agent-id"] == "ops-bot"
    assert req_headers["x-roles"] == "admin"
    assert req_body == {"older_than_days": 7, "include_offloaded": False, "limit": 50}
    assert req_timeout == 15.0

    # 2. Default flags (--older-than-days=0, include_offloaded=True, limit=100) + human output
    rc_human = cli.main(
        [
            "archive",
            "--space",
            "team:eng",
            "--include-offloaded",
            "--base-url",
            "https://memohub.example.com",
            "--api-key",
            api_secret,
        ]
    )
    assert rc_human == 0
    human_cap = capsys.readouterr()
    assert "MemoHub Cold Archive" in human_cap.out
    assert "4096" in human_cap.out
    assert api_secret not in (human_cap.out + human_cap.err)
    assert captured_requests[1][2] == {
        "older_than_days": 0,
        "include_offloaded": True,
        "limit": 100,
    }

    # 3. HTTP 403 error echoing secrets MUST redact all of them
    def _err_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={
                "detail": (
                    f"Forbidden for {api_secret} kms={kms_secret} s3={s3_secret} "
                    f"redis=redis://:{redis_pw}@127.0.0.1:6379/0"
                )
            },
        )

    monkeypatch.setattr(
        cli,
        "_create_http_client",
        lambda _url, *, timeout=60.0: httpx.Client(
            transport=httpx.MockTransport(_err_handler),
            timeout=timeout,
            trust_env=False,
        ),
    )
    rc_403 = cli.main(["archive", "--space", "team:eng", "--base-url", "http://127.0.0.1:8765"])
    assert rc_403 == 1
    err_403 = capsys.readouterr()
    assert "HTTP 403" in err_403.err
    for secret in (api_secret, kms_secret, s3_secret, redis_pw):
        assert secret not in (err_403.out + err_403.err)
    assert "[REDACTED]" in err_403.err

    # 4. Transport failure redacts secrets
    def _transport_fail(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Connection failed api={api_secret} s3={s3_secret}")

    monkeypatch.setattr(
        cli,
        "_create_http_client",
        lambda _url, *, timeout=60.0: httpx.Client(
            transport=httpx.MockTransport(_transport_fail),
            timeout=timeout,
            trust_env=False,
        ),
    )
    rc_conn = cli.main(["archive", "--space", "team:eng", "--base-url", "http://127.0.0.1:8765"])
    assert rc_conn == 1
    err_conn = capsys.readouterr()
    assert api_secret not in (err_conn.out + err_conn.err)
    assert s3_secret not in (err_conn.out + err_conn.err)
    assert "[REDACTED]" in err_conn.err

    # 5. Argument & URL validation -> exit 2, never leak secrets
    for bad_argv in (
        ["archive", "--space", "   "],
        ["archive", "--space", "team:eng", "--base-url", "ftp://127.0.0.1:8765"],
        [
            "archive",
            "--space",
            "team:eng",
            "--base-url",
            f"http://user:{api_secret}@127.0.0.1:8765",
        ],
        ["archive", "--space", "team:eng", "--base-url", "http://127.0.0.1:99999"],
        ["archive", "--space", "team:eng", "--older-than-days", "-1"],
        ["archive", "--space", "team:eng", "--limit", "0"],
        ["archive", "--space", "team:eng", "--limit", "1001"],
        ["archive", "--space", "team:eng", "--timeout", "0"],
    ):
        rc_bad = cli.main(bad_argv)
        assert rc_bad == 2, f"Expected exit 2 for {bad_argv}"
        bad_out = capsys.readouterr()
        assert api_secret not in (bad_out.out + bad_out.err)


def test_cli_doctor_json_and_human_redact_redis_archive_and_kms_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `doctor --json` exposes enterprise flags and never leaks Redis/KMS/S3 secrets."""
    redis_pw = "redis-doc-ultra-secret-1111"
    kms_key = "a" * 64
    kms_token = "kms-http-bearer-ultra-secret-2222"
    s3_ak = "s3-access-key-ultra-secret-3333"
    s3_sk = "s3-secret-key-ultra-secret-4444"

    # 1. Defaults: disabled & unconfigured, Personal mode stays ready
    _isolate_enterprise_env(monkeypatch, tmp_path)
    assert cli.main(["doctor", "--json"]) == 0
    default_report = json.loads(capsys.readouterr().out)
    assert default_report["redis_enabled"] is False
    assert default_report["redis_configured"] is False
    assert default_report["redis_url_redacted"] == ""
    assert default_report["archive_enabled"] is False
    assert default_report["archive_configured"] is False
    assert default_report["kms_provider"] == "local"
    assert default_report["kms_configured"] is False
    assert default_report["ready_for_mode"] is True

    # 2. Enabled & fully configured (local KMS + Redis + S3): zero secret leakage
    _isolate_enterprise_env(
        monkeypatch,
        tmp_path,
        MEMOHUB_ENABLE_REDIS="true",
        MEMOHUB_REDIS_URL=f"redis://:{redis_pw}@redis.internal:6379/0",
        MEMOHUB_KMS_PROVIDER="local",
        MEMOHUB_KMS_MASTER_KEY=kms_key,
        MEMOHUB_KMS_HTTP_TOKEN=kms_token,
        MEMOHUB_ENABLE_ARCHIVE="true",
        MEMOHUB_ARCHIVE_S3_ENDPOINT="http://127.0.0.1:9000",
        MEMOHUB_ARCHIVE_S3_BUCKET="memohub-cold",
        MEMOHUB_ARCHIVE_S3_ACCESS_KEY=s3_ak,
        MEMOHUB_ARCHIVE_S3_SECRET_KEY=s3_sk,
    )
    assert cli.main(["doctor", "--json"]) == 0
    json_cap = capsys.readouterr()
    combined_json = json_cap.out + json_cap.err
    for secret in (redis_pw, kms_key, kms_token, s3_ak, s3_sk):
        assert secret not in combined_json
    report = json.loads(json_cap.out)
    assert report["redis_enabled"] is True
    assert report["redis_configured"] is True
    assert report["redis_url_redacted"] == "redis://:***@redis.internal:6379/0"
    assert report["archive_enabled"] is True
    assert report["archive_configured"] is True
    assert report["kms_provider"] == "local"
    assert report["kms_configured"] is True
    assert report["ready_for_mode"] is True

    # Human-readable doctor output also redacts every secret
    assert cli.main(["doctor"]) == 0
    human_cap = capsys.readouterr()
    combined_human = human_cap.out + human_cap.err
    for secret in (redis_pw, kms_key, kms_token, s3_ak, s3_sk):
        assert secret not in combined_human
    assert "redis://:***@redis.internal:6379/0" in human_cap.out

    # 3. Query-string Redis password & HTTP KMS provider
    query_pw = "redis-query-secret-5555"
    _isolate_enterprise_env(
        monkeypatch,
        tmp_path,
        MEMOHUB_ENABLE_REDIS="true",
        MEMOHUB_REDIS_URL=f"redis://127.0.0.1:6379/0?password={query_pw}",
        MEMOHUB_KMS_PROVIDER="http",
        MEMOHUB_KMS_HTTP_URL="https://kms.internal.example/v1",
        MEMOHUB_KMS_HTTP_TOKEN=kms_token,
    )
    assert cli.main(["doctor", "--json"]) == 0
    q_cap = capsys.readouterr()
    assert query_pw not in (q_cap.out + q_cap.err)
    assert kms_token not in (q_cap.out + q_cap.err)
    q_report = json.loads(q_cap.out)
    assert q_report["redis_url_redacted"] == "redis://127.0.0.1:6379/0?password=***"
    assert q_report["kms_provider"] == "http"
    assert q_report["kms_configured"] is True

    # 4. Enabled with missing/invalid config flips ready_for_mode to False
    _isolate_enterprise_env(
        monkeypatch,
        tmp_path,
        MEMOHUB_ENABLE_REDIS="true",
        MEMOHUB_REDIS_URL="http://invalid-scheme:6379/0",
        MEMOHUB_ENABLE_ARCHIVE="true",
        MEMOHUB_KMS_PROVIDER="local",
        MEMOHUB_KMS_MASTER_KEY="",
    )
    assert cli.main(["doctor", "--json"]) == 0
    bad_report = json.loads(capsys.readouterr().out)
    assert bad_report["redis_enabled"] is True
    assert bad_report["redis_configured"] is False
    assert bad_report["archive_enabled"] is True
    assert bad_report["archive_configured"] is False
    assert bad_report["kms_configured"] is False
    assert bad_report["ready_for_mode"] is False
    assert "MEMOHUB_REDIS_URL" in bad_report["missing_requirements"]
    assert "MEMOHUB_KMS_MASTER_KEY" in bad_report["missing_requirements"]

    # 5. _sanitize_error_text masks new enterprise secrets and Redis URL password
    cfg = Settings(
        _env_file=None,
        kms_master_key=kms_key,
        kms_http_token=kms_token,
        archive_s3_access_key=s3_ak,
        archive_s3_secret_key=s3_sk,
        redis_url=f"redis://:{redis_pw}@redis.internal:6379/0",
    )
    sanitized = cli._sanitize_error_text(
        f"Failed with {kms_key} {kms_token} {s3_ak} {s3_sk} pw={redis_pw} "
        f"redis://:{redis_pw}@redis.internal:6379/0",
        cfg,
    )
    for secret in (redis_pw, kms_key, kms_token, s3_ak, s3_sk):
        assert secret not in sanitized
    assert "redis://:***@redis.internal:6379/0" in sanitized

    # 6. _cmd_eval cfg=None fallback also redacts KMS, S3, and Redis secrets
    _isolate_enterprise_env(
        monkeypatch,
        tmp_path,
        MEMOHUB_KMS_MASTER_KEY=kms_key,
        MEMOHUB_KMS_HTTP_TOKEN=kms_token,
        MEMOHUB_ARCHIVE_S3_ACCESS_KEY=s3_ak,
        MEMOHUB_ARCHIVE_S3_SECRET_KEY=s3_sk,
        MEMOHUB_REDIS_URL=f"redis://:{redis_pw}@redis.internal:6379/0",
    )

    def _boom_settings() -> Settings:
        raise ValueError(
            f"Init failed kms={kms_key} tok={kms_token} ak={s3_ak} sk={s3_sk} "
            f"url=redis://:{redis_pw}@redis.internal:6379/0"
        )

    monkeypatch.setattr(cli, "Settings", _boom_settings)
    assert cli.main(["eval"]) == 2
    eval_cap = capsys.readouterr()
    for secret in (redis_pw, kms_key, kms_token, s3_ak, s3_sk):
        assert secret not in (eval_cap.out + eval_cap.err)
    assert "redis://:***@redis.internal:6379/0" in eval_cap.err


def test_cli_redacts_malformed_schemeless_and_colonless_redis_urls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Schemeless raw secrets and colon-less redis://secret@host MUST NEVER leak in CLI/doctor."""
    raw_secret = "my-raw-redis-secret"
    colonless_secret = "my-secret"
    colonless_url = f"redis://{colonless_secret}@127.0.0.1:6379/0"

    assert cli.redact_redis_url(raw_secret) == "[REDACTED_URL]"
    assert cli.redact_redis_url(colonless_url) == "redis://***@127.0.0.1:6379/0"
    assert cli.redact_redis_url("redis://:pw@127.0.0.1:6379/0") == "redis://:***@127.0.0.1:6379/0"
    assert (
        cli.redact_dsn("postgresql://memohub@127.0.0.1:5432/memohub")
        == "postgresql://memohub@127.0.0.1:5432/memohub"
    )

    for bad_url, secret_token, expected_redacted in (
        (raw_secret, raw_secret, "[REDACTED_URL]"),
        (colonless_url, colonless_secret, "redis://***@127.0.0.1:6379/0"),
    ):
        _isolate_enterprise_env(
            monkeypatch,
            tmp_path,
            MEMOHUB_ENABLE_REDIS="true",
            MEMOHUB_REDIS_URL=bad_url,
        )
        assert cli.main(["doctor", "--json"]) == 0
        doc_cap = capsys.readouterr()
        assert secret_token not in (doc_cap.out + doc_cap.err)
        report = json.loads(doc_cap.out)
        assert report["redis_url_redacted"] == expected_redacted

        assert cli.main(["doctor"]) == 0
        human_cap = capsys.readouterr()
        assert secret_token not in (human_cap.out + human_cap.err)
        assert expected_redacted in human_cap.out

        cfg = Settings(_env_file=None, enable_redis=True, redis_url=bad_url)
        sanitized = cli._sanitize_error_text(
            f"Redis init failed url={bad_url} token={secret_token}", cfg
        )
        assert secret_token not in sanitized
        assert expected_redacted in sanitized

        def _boom_malformed(raw_val: str = bad_url, tok: str = secret_token) -> Settings:
            raise ValueError(f"Settings boom url={raw_val} secret={tok}")

        with monkeypatch.context() as mp:
            mp.setattr(cli, "Settings", _boom_malformed)
            assert cli.main(["eval"]) == 2
        ev_cap = capsys.readouterr()
        assert secret_token not in (ev_cap.out + ev_cap.err)
        assert expected_redacted in ev_cap.err


def test_cli_doctor_and_error_sanitizers_cover_erasure_cert_signing_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify doctor `erasure_cert_signing_configured` & full scrubbing of signing key secret."""
    cert_secret = "erasure-cert-hmac-ultra-secret-8877"
    kms_key = "b" * 64

    # 1. Both erasure_cert_signing_key and kms_master_key unset -> False
    _isolate_enterprise_env(monkeypatch, tmp_path)
    assert cli.main(["doctor", "--json"]) == 0
    unset_report = json.loads(capsys.readouterr().out)
    assert unset_report["erasure_cert_signing_configured"] is False

    # 2. Only MEMOHUB_ERASURE_CERT_SIGNING_KEY set -> True, never leaked in JSON or human output
    _isolate_enterprise_env(
        monkeypatch,
        tmp_path,
        MEMOHUB_ERASURE_CERT_SIGNING_KEY=cert_secret,
        MEMOHUB_KMS_MASTER_KEY="",
    )
    assert cli.main(["doctor", "--json"]) == 0
    json_cap = capsys.readouterr()
    assert cert_secret not in (json_cap.out + json_cap.err)
    cert_report = json.loads(json_cap.out)
    assert cert_report["erasure_cert_signing_configured"] is True

    assert cli.main(["doctor"]) == 0
    human_cap = capsys.readouterr()
    assert cert_secret not in (human_cap.out + human_cap.err)
    assert "signing_configured=True" in human_cap.out

    # 3. Only MEMOHUB_KMS_MASTER_KEY set -> True (fallback derivation supported)
    _isolate_enterprise_env(
        monkeypatch,
        tmp_path,
        MEMOHUB_ERASURE_CERT_SIGNING_KEY="",
        MEMOHUB_KMS_MASTER_KEY=kms_key,
    )
    assert cli.main(["doctor", "--json"]) == 0
    kms_cap = capsys.readouterr()
    assert kms_key not in (kms_cap.out + kms_cap.err)
    kms_report = json.loads(kms_cap.out)
    assert kms_report["erasure_cert_signing_configured"] is True

    # 4. _sanitize_error_text scrubs erasure_cert_signing_key
    cfg = Settings(_env_file=None, erasure_cert_signing_key=cert_secret)
    sanitized = cli._sanitize_error_text(f"Cert signing error key={cert_secret}", cfg)
    assert cert_secret not in sanitized
    assert "[REDACTED]" in sanitized

    # 5. _cmd_eval cfg=None fallback scrubs MEMOHUB_ERASURE_CERT_SIGNING_KEY
    _isolate_enterprise_env(
        monkeypatch,
        tmp_path,
        MEMOHUB_ERASURE_CERT_SIGNING_KEY=cert_secret,
    )

    def _boom_cert() -> Settings:
        raise ValueError(f"Settings boom cert_key={cert_secret}")

    with monkeypatch.context() as mp:
        mp.setattr(cli, "Settings", _boom_cert)
        assert cli.main(["eval"]) == 2
    eval_cap = capsys.readouterr()
    assert cert_secret not in (eval_cap.out + eval_cap.err)
    assert "[REDACTED]" in eval_cap.err

    # 6. _cmd_dream HTTP error also scrubs MEMOHUB_ERASURE_CERT_SIGNING_KEY
    def _dream_err(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": f"Dream failed key={cert_secret}"})

    with monkeypatch.context() as mp:
        mp.setattr(
            cli,
            "_create_http_client",
            lambda _url, *, timeout=60.0: httpx.Client(
                transport=httpx.MockTransport(_dream_err),
                timeout=timeout,
                trust_env=False,
            ),
        )
        rc_dream = cli.main(
            ["dream", "--space", "team:eng", "--base-url", "http://127.0.0.1:8765"]
        )
        assert rc_dream == 1
    dream_cap = capsys.readouterr()
    assert cert_secret not in (dream_cap.out + dream_cap.err)
    assert "[REDACTED]" in dream_cap.err



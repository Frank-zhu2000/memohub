"""One-command operational CLI launcher and diagnostics for MemoHub."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import importlib.util
import ipaddress
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit, urlunsplit

import httpx
import uvicorn

from memohub import __version__
from memohub.config import Settings
from memohub.exceptions import ConfigurationError, InvalidInputError
from memohub.mcp_server.server import McpServerConfig, build_streamable_http_app
from memohub.proxy.app import (
    build_proxy_config_from_args,
    create_proxy_app,
    format_proxy_banner,
    redact_secrets,
)

_LIBPQ_PASSWORD_RE = re.compile(
    r"(?i)(\bpassword\s*=\s*)(?:'(?:\\.|[^'])*'|\"(?:\\.|[^\"])*\"|\S+)"
)
_QUERY_PASSWORD_RE = re.compile(r"(?i)(^|&)(password=)[^&]*")
_ALLOWED_REDIS_SCHEMES = frozenset({"redis", "rediss", "unix"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MCP_STARTUP_TIMEOUT_S = 2.0
_MCP_STARTUP_POLL_S = 0.02
_MCP_GRACEFUL_TIMEOUT_S = 5.0
_MCP_FORCE_TIMEOUT_S = 2.0


def _configure_utf8_stdio() -> None:
    """Safely switch stdout and stderr to UTF-8 on Windows consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def redact_dsn(dsn: str) -> str:
    """Mask userinfo or keyword/query password in a Postgres DSN or Redis URL."""
    raw = dsn.strip()
    if not raw:
        return dsn
    if "://" not in raw:
        return _LIBPQ_PASSWORD_RE.sub(r"\1***", dsn)

    try:
        parts = urlsplit(raw)
    except ValueError:
        return dsn

    netloc = parts.netloc
    changed = False
    if "@" in netloc:
        userinfo, hostport = netloc.rsplit("@", 1)
        if ":" in userinfo:
            username, _password = userinfo.split(":", 1)
            netloc = f"{username}:***@{hostport}"
            changed = True

    query = parts.query
    if query:
        redacted_query = _QUERY_PASSWORD_RE.sub(r"\1\2***", query)
        if redacted_query != query:
            query = redacted_query
            changed = True

    if not changed:
        return dsn
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def redact_redis_url(url: str) -> str:
    """Mask embedded credentials, colon-less userinfo, or schemeless raw secrets in Redis URL."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    if "://" not in cleaned:
        return "[REDACTED_URL]"
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return "[REDACTED_URL]"

    netloc = parts.netloc
    if "@" in netloc:
        userinfo, hostport = netloc.rsplit("@", 1)
        if ":" in userinfo:
            username, _password = userinfo.split(":", 1)
            netloc = f"{username}:***@{hostport}"
        else:
            netloc = f"***@{hostport}"
    query = _QUERY_PASSWORD_RE.sub(r"\1\2***", parts.query) if parts.query else parts.query
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def _extract_url_password(url: str) -> str:
    """Extract embedded password, colon-less Redis secret, or schemeless raw secret from URL."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    if "://" not in cleaned:
        return cleaned
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return cleaned
    if parts.password:
        return parts.password
    if parts.scheme.lower() in {"redis", "rediss"} and parts.username:
        return parts.username
    if parts.query:
        query_params = parse_qs(parts.query, keep_blank_values=False)
        for key, values in query_params.items():
            if key.lower() == "password" and values:
                return values[0]
    return ""


def _env_fallback_secrets() -> tuple[str, ...]:
    """Collect configured secret env vars for safe redaction when Settings is unavailable."""
    return (
        os.getenv("MEMOHUB_PROXY_API_KEY", ""),
        os.getenv("MEMOHUB_API_KEY", ""),
        os.getenv("MEMOHUB_WEBHOOK_SIGNING_SECRET", ""),
        os.getenv("MEMOHUB_LLM_API_KEY", ""),
        os.getenv("MEMOHUB_EMBEDDING_API_KEY", ""),
        os.getenv("MEMOHUB_JUDGE_API_KEY", ""),
        os.getenv("MEMOHUB_RERANK_API_KEY", ""),
        os.getenv("MEMOHUB_DECISION_MODEL_API_KEY", ""),
        os.getenv("MEMOHUB_VLM_API_KEY", ""),
        os.getenv("MEMOHUB_MINERU_API_KEY", ""),
        os.getenv("MEMOHUB_ASR_API_KEY", ""),
        os.getenv("MEMOHUB_KMS_MASTER_KEY", ""),
        os.getenv("MEMOHUB_KMS_HTTP_TOKEN", ""),
        os.getenv("MEMOHUB_ARCHIVE_S3_ACCESS_KEY", ""),
        os.getenv("MEMOHUB_ARCHIVE_S3_SECRET_KEY", ""),
        os.getenv("MEMOHUB_ERASURE_CERT_SIGNING_KEY", ""),
        os.getenv("MEMOHUB_OTEL_HEADERS_JSON", ""),
        _extract_url_password(os.getenv("MEMOHUB_REDIS_URL", "")),
    )


def _is_valid_redis_url(url: str) -> bool:
    """Validate Redis connection URL scheme and endpoint without importing redis."""
    cleaned = url.strip()
    if not cleaned:
        return False
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if scheme not in _ALLOWED_REDIS_SCHEMES:
        return False
    if scheme == "unix":
        return bool(parts.path.strip())
    if not parts.hostname:
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    return port is None or (1 <= port <= 65535)


def _check_sqlite_vec() -> tuple[bool, str | None]:
    """Verify sqlite_vec extension loads into a transient in-memory sqlite3 connection."""
    if importlib.util.find_spec("sqlite_vec") is None:
        return False, None
    conn = None
    try:
        sqlite3_mod = importlib.import_module("sqlite3")
        sqlite_vec_mod = importlib.import_module("sqlite_vec")
        conn = sqlite3_mod.connect(":memory:")
        conn.enable_load_extension(True)
        sqlite_vec_mod.load(conn)
        conn.enable_load_extension(False)
        row = conn.execute("SELECT vec_version()").fetchone()
        version = str(row[0]) if row and row[0] is not None else None
        return True, version
    except Exception:
        return False, None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _build_effective_settings(
    *,
    mode: str | None = None,
    host: str | None = None,
    port: int | None = None,
    sqlite_path: str | None = None,
    md_export_dir: str | None = None,
    postgres_dsn: str | None = None,
) -> Settings:
    """Load fresh Settings from env/.env and apply explicit CLI overrides."""
    cfg = Settings()
    updates: dict[str, Any] = {}
    if mode is not None:
        updates["mode"] = mode
    if host is not None:
        updates["host"] = host
    if port is not None:
        updates["port"] = port
    if sqlite_path is not None:
        updates["sqlite_path"] = sqlite_path
    if md_export_dir is not None:
        updates["md_export_dir"] = md_export_dir
    if postgres_dsn is not None:
        updates["postgres_dsn"] = postgres_dsn
    if updates:
        return Settings.model_validate({**cfg.model_dump(), **updates})
    return cfg


def collect_doctor_report(cfg: Settings) -> dict[str, Any]:
    """Inspect runtime prerequisites and configuration without exposing raw secrets."""
    sqlite_vec_ok, sqlite_vec_version = _check_sqlite_vec()
    jieba_ok = importlib.util.find_spec("jieba") is not None
    psycopg_ok = importlib.util.find_spec("psycopg") is not None
    pgvector_ok = importlib.util.find_spec("pgvector") is not None
    redis_ok = importlib.util.find_spec("redis") is not None
    mcp_ok = importlib.util.find_spec("mcp") is not None
    docker_ok = shutil.which("docker") is not None

    llm_ok = bool(cfg.llm_api_key.strip())
    emb_ok = bool(cfg.embedding_api_key.strip())
    team_key_ok = bool(cfg.api_key.strip())
    judge_key_ok = bool(cfg.judge_api_key.strip())
    judge_url_ok = bool(cfg.judge_base_url.strip())
    judge_model_ok = bool(cfg.judge_model.strip())
    rerank_enabled = bool(cfg.enable_rerank)
    rerank_key_ok = bool(cfg.rerank_api_key.strip())
    rerank_model_ok = bool(cfg.rerank_model.strip())
    rerank_url_ok = bool(cfg.rerank_base_url.strip())
    dec_url_ok = bool(cfg.decision_model_base_url.strip())
    dec_key_ok = bool(cfg.decision_model_api_key.strip())
    dec_name_ok = bool(cfg.decision_model_name.strip())
    if not dec_url_ok and not dec_key_ok and not dec_name_ok:
        decision_model_mode = "fallback_to_llm"
        decision_model_configured = llm_ok
    elif dec_key_ok:
        decision_model_mode = "dedicated"
        decision_model_configured = True
    else:
        decision_model_mode = "misconfigured"
        decision_model_configured = False
    redis_enabled = bool(cfg.enable_redis)
    redis_configured = _is_valid_redis_url(cfg.redis_url)
    redis_url_redacted = redact_redis_url(cfg.redis_url) if cfg.redis_url.strip() else ""
    kms_provider = cfg.kms_provider
    if kms_provider == "local":
        kms_configured = bool(cfg.kms_master_key.strip())
    else:
        kms_configured = bool(cfg.kms_http_url.strip() and cfg.kms_http_token.strip())
    archive_enabled = bool(cfg.enable_archive)
    archive_configured = bool(
        cfg.archive_s3_endpoint.strip()
        and cfg.archive_s3_bucket.strip()
        and cfg.archive_s3_access_key.strip()
        and cfg.archive_s3_secret_key.strip()
    )
    erasure_cert_signing_configured = bool(
        cfg.erasure_cert_signing_key.strip() or cfg.kms_master_key.strip()
    )
    otel_enabled = bool(cfg.enable_otel)
    otel_endpoint_configured = bool(cfg.otel_exporter_otlp_endpoint.strip())
    otel_headers_configured = bool(cfg.otel_headers_json.strip())
    vlm_configured = bool(
        cfg.vlm_api_key.strip() and cfg.vlm_base_url.strip() and cfg.vlm_model.strip()
    )
    mineru_mode = cfg.mineru_mode
    mineru_configured = bool(
        cfg.mineru_base_url.strip()
        and (mineru_mode == "self_hosted" or bool(cfg.mineru_api_key.strip()))
    )
    asr_mode = cfg.asr_mode
    asr_configured = bool(
        cfg.asr_api_key.strip() and cfg.asr_base_url.strip() and cfg.asr_model.strip()
    )
    ffmpeg_ok = shutil.which("ffmpeg") is not None
    pg_dsn_ok = bool(cfg.postgres_dsn.strip())
    sqlite_path_ok = bool(cfg.sqlite_path.strip())

    missing: list[str] = []
    warnings: list[str] = []

    if not jieba_ok:
        missing.append("jieba")
    if cfg.mode == "personal":
        if not sqlite_vec_ok:
            missing.append("sqlite_vec")
        if not sqlite_path_ok:
            missing.append("MEMOHUB_SQLITE_PATH")
    else:
        if not psycopg_ok:
            missing.append("psycopg")
        if not pgvector_ok:
            missing.append("pgvector")
        if not pg_dsn_ok:
            missing.append("MEMOHUB_POSTGRES_DSN")
        if not team_key_ok:
            warnings.append("MEMOHUB_API_KEY is not set; team Bearer auth is disabled.")

    if redis_enabled:
        if not redis_ok:
            missing.append("redis")
        if not redis_configured:
            missing.append("MEMOHUB_REDIS_URL")

    if archive_enabled:
        if not cfg.archive_s3_endpoint.strip():
            missing.append("MEMOHUB_ARCHIVE_S3_ENDPOINT")
        if not cfg.archive_s3_bucket.strip():
            missing.append("MEMOHUB_ARCHIVE_S3_BUCKET")
        if not cfg.archive_s3_access_key.strip():
            missing.append("MEMOHUB_ARCHIVE_S3_ACCESS_KEY")
        if not cfg.archive_s3_secret_key.strip():
            missing.append("MEMOHUB_ARCHIVE_S3_SECRET_KEY")
        if kms_provider == "local":
            if not cfg.kms_master_key.strip():
                missing.append("MEMOHUB_KMS_MASTER_KEY")
        else:
            if not cfg.kms_http_url.strip():
                missing.append("MEMOHUB_KMS_HTTP_URL")
            if not cfg.kms_http_token.strip():
                missing.append("MEMOHUB_KMS_HTTP_TOKEN")

    if not llm_ok:
        missing.append("MEMOHUB_LLM_API_KEY")
    if not emb_ok:
        missing.append("MEMOHUB_EMBEDDING_API_KEY")
    if otel_enabled and not otel_endpoint_configured:
        missing.append("MEMOHUB_OTEL_EXPORTER_OTLP_ENDPOINT")

    utf8_ok = bool(sys.flags.utf8_mode or os.getenv("PYTHONUTF8") == "1")
    if not utf8_ok:
        warnings.append("PYTHONUTF8=1 is recommended on Windows for UTF-8 path and stdio safety.")

    return {
        "mode": cfg.mode,
        "python_version": platform.python_version(),
        "utf8_mode": utf8_ok,
        "sqlite_vec_loadable": sqlite_vec_ok,
        "sqlite_vec_version": sqlite_vec_version,
        "jieba_installed": jieba_ok,
        "psycopg_installed": psycopg_ok,
        "pgvector_installed": pgvector_ok,
        "redis_installed": redis_ok,
        "mcp_installed": mcp_ok,
        "docker_available": docker_ok,
        "llm_api_key_configured": llm_ok,
        "embedding_api_key_configured": emb_ok,
        "team_api_key_configured": team_key_ok,
        "judge_api_key_configured": judge_key_ok,
        "judge_base_url_configured": judge_url_ok,
        "judge_model_configured": judge_model_ok,
        "rerank_enabled": rerank_enabled,
        "rerank_api_key_configured": rerank_key_ok,
        "rerank_model_configured": rerank_model_ok,
        "rerank_base_url_configured": rerank_url_ok,
        "decision_model_mode": decision_model_mode,
        "decision_model_configured": decision_model_configured,
        "decision_model_api_key_configured": dec_key_ok,
        "redis_enabled": redis_enabled,
        "redis_configured": redis_configured,
        "redis_url_redacted": redis_url_redacted,
        "archive_enabled": archive_enabled,
        "archive_configured": archive_configured,
        "kms_provider": kms_provider,
        "kms_configured": kms_configured,
        "erasure_cert_signing_configured": erasure_cert_signing_configured,
        "otel_enabled": otel_enabled,
        "otel_endpoint_configured": otel_endpoint_configured,
        "otel_headers_configured": otel_headers_configured,
        "otel_service_name": cfg.otel_service_name,
        "vlm_configured": vlm_configured,
        "mineru_mode": mineru_mode,
        "mineru_configured": mineru_configured,
        "asr_mode": asr_mode,
        "asr_configured": asr_configured,
        "ffmpeg_available": ffmpeg_ok,
        "attachment_dir": cfg.attachment_dir,
        "attachment_max_bytes": int(cfg.attachment_max_bytes),
        "dream_background_enabled": bool(cfg.dream_interval_s > 0.0),
        "dream_interval_s": float(cfg.dream_interval_s),
        "offload_threshold_chars": int(cfg.offload_threshold_chars),
        "sqlite_path": cfg.sqlite_path,
        "md_export_dir": cfg.md_export_dir,
        "enable_md_projection": cfg.enable_md_projection,
        "postgres_dsn_redacted": redact_dsn(cfg.postgres_dsn),
        "missing_requirements": missing,
        "warnings": warnings,
        "ready_for_mode": len(missing) == 0,
    }


def export_openapi_schema(output_path: Path | None = None, *, indent: int = 2) -> str:
    """Serialize MemoHub FastAPI OpenAPI schema to deterministic UTF-8 JSON."""
    import memohub.api.app as app_module

    schema = app_module.app.openapi()
    payload = json.dumps(schema, ensure_ascii=False, indent=indent, sort_keys=True)
    if output_path is not None:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{payload}\n", encoding="utf-8")
    return payload


def _loopback_connect_host(bind_host: str) -> str:
    stripped = bind_host.strip()
    if stripped in {"", "0.0.0.0", "::"}:
        return "127.0.0.1"
    if ":" in stripped and not stripped.startswith("["):
        return f"[{stripped}]"
    return stripped


def _build_mcp_config(cfg: Settings, args: argparse.Namespace) -> McpServerConfig:
    base_mcp = McpServerConfig.from_env()
    connect_host = _loopback_connect_host(cfg.host)
    return replace(
        base_mcp,
        base_url=f"http://{connect_host}:{cfg.port}",
        api_key=cfg.api_key,
        transport="streamable-http",
        host=args.mcp_host,
        port=args.mcp_port,
        path=args.mcp_path,
    )


def _apply_runtime_settings(cfg: Settings) -> None:
    """Synchronize effective runtime settings onto app singleton and reset stale engine."""
    import memohub.api.app as app_module

    for field_name in Settings.model_fields:
        setattr(app_module.settings, field_name, getattr(cfg, field_name))
    app_module._engine = None


def _format_storage_summary(cfg: Settings) -> str:
    if cfg.mode == "team":
        auth_state = "enabled" if cfg.api_key.strip() else "disabled"
        return f"postgres={redact_dsn(cfg.postgres_dsn)} (bearer_auth={auth_state})"
    md_state = cfg.md_export_dir if cfg.enable_md_projection else "disabled"
    return f"sqlite={cfg.sqlite_path}, md={md_state}"


def _print_startup_banner(
    cfg: Settings,
    *,
    mcp_cfg: McpServerConfig | None = None,
    check_only: bool = False,
) -> None:
    connect_host = _loopback_connect_host(cfg.host)
    api_url = f"http://{connect_host}:{cfg.port}"
    bind_suffix = "" if connect_host == cfg.host else f" (bind={cfg.host}:{cfg.port})"
    action = "Preflight check" if check_only else "Starting"
    print(f"MemoHub v{__version__} - {action} ({cfg.mode} mode)")
    print(f"  API URL:      {api_url}{bind_suffix}")
    print(f"  OpenAPI Docs: {api_url}/docs")
    print(f"  Mem0 Compat:  {api_url}/compat/mem0/v1/memories")
    print(f"  Storage:      {_format_storage_summary(cfg)}")
    if mcp_cfg is not None:
        mcp_host = _loopback_connect_host(mcp_cfg.host)
        print(f"  MCP HTTP:     http://{mcp_host}:{mcp_cfg.port}{mcp_cfg.path}")


def _sanitize_error_text(text: str, cfg: Settings) -> str:
    sanitized = text
    if cfg.postgres_dsn:
        sanitized = sanitized.replace(cfg.postgres_dsn, redact_dsn(cfg.postgres_dsn))
    if cfg.redis_url:
        sanitized = sanitized.replace(cfg.redis_url, redact_redis_url(cfg.redis_url))
    redis_pw = _extract_url_password(cfg.redis_url)
    for secret in (
        cfg.api_key,
        cfg.webhook_signing_secret,
        cfg.llm_api_key,
        cfg.embedding_api_key,
        cfg.judge_api_key,
        cfg.rerank_api_key,
        cfg.decision_model_api_key,
        cfg.kms_master_key,
        cfg.kms_http_token,
        cfg.archive_s3_access_key,
        cfg.archive_s3_secret_key,
        cfg.erasure_cert_signing_key,
        cfg.erasure_cert_signing_key.strip(),
        redis_pw,
    ):
        if secret:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    return sanitized


def _format_mcp_error(exc: BaseException, cfg: Settings, mcp_cfg: McpServerConfig) -> str:
    if isinstance(exc, SystemExit):
        detail = f"exit code {exc.code}" if exc.code is not None else "startup failure"
    else:
        raw = str(exc).strip() or type(exc).__name__
        detail = _sanitize_error_text(raw, cfg)
    return f"Error: MCP HTTP server failed on {mcp_cfg.host}:{mcp_cfg.port} ({detail})."


def _run_api_and_optional_mcp(
    cfg: Settings,
    *,
    with_mcp: bool,
    mcp_cfg: McpServerConfig | None = None,
) -> int:
    if not with_mcp:
        uvicorn.run("memohub.api.app:app", host=cfg.host, port=cfg.port, reload=False)
        return 0

    assert mcp_cfg is not None
    mcp_app = build_streamable_http_app(mcp_cfg)
    mcp_server = uvicorn.Server(
        uvicorn.Config(
            mcp_app,
            host=mcp_cfg.host,
            port=mcp_cfg.port,
        )
    )
    mcp_error: BaseException | None = None

    def _serve_mcp() -> None:
        nonlocal mcp_error
        try:
            mcp_server.run()
        except BaseException as exc:
            mcp_error = exc

    mcp_thread = threading.Thread(
        target=_serve_mcp,
        name="memohub-mcp-http",
        daemon=False,
    )
    mcp_thread.start()

    startup_deadline = time.monotonic() + _MCP_STARTUP_TIMEOUT_S
    while (
        not getattr(mcp_server, "started", False)
        and mcp_thread.is_alive()
        and mcp_error is None
        and time.monotonic() < startup_deadline
    ):
        time.sleep(_MCP_STARTUP_POLL_S)

    if mcp_error is not None:
        mcp_thread.join(timeout=1.0)
        print(_format_mcp_error(mcp_error, cfg, mcp_cfg), file=sys.stderr)
        return 1

    try:
        uvicorn.run("memohub.api.app:app", host=cfg.host, port=cfg.port, reload=False)
    finally:
        mcp_server.should_exit = True
        mcp_thread.join(timeout=_MCP_GRACEFUL_TIMEOUT_S)
        if mcp_thread.is_alive():
            mcp_server.force_exit = True
            mcp_thread.join(timeout=_MCP_FORCE_TIMEOUT_S)

    if mcp_error is not None:
        print(_format_mcp_error(mcp_error, cfg, mcp_cfg), file=sys.stderr)
        return 1
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    cfg = _build_effective_settings(mode=args.mode)
    report = collect_doctor_report(cfg)
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    print(f"MemoHub Doctor (mode={report['mode']})")
    print(f"  Python:         {report['python_version']} (utf8_mode={report['utf8_mode']})")
    print(
        "  Personal deps:  "
        f"sqlite_vec={report['sqlite_vec_loadable']} "
        f"(version={report['sqlite_vec_version'] or 'n/a'}), "
        f"jieba={report['jieba_installed']}"
    )
    print(
        "  Team deps:      "
        f"psycopg={report['psycopg_installed']}, "
        f"pgvector={report['pgvector_installed']}, "
        f"docker={report['docker_available']}"
    )
    print(f"  MCP SDK:        {report['mcp_installed']}")
    print(
        "  API keys:       "
        f"llm={report['llm_api_key_configured']}, "
        f"embedding={report['embedding_api_key_configured']}, "
        f"team_bearer={report['team_api_key_configured']}, "
        f"judge={report['judge_api_key_configured']}, "
        f"rerank={report['rerank_api_key_configured']} (enabled={report['rerank_enabled']})"
    )
    print(
        "  Dream worker:   "
        f"background_enabled={report['dream_background_enabled']} "
        f"(interval_s={report['dream_interval_s']})"
    )
    print(f"  Offload limit:  {report['offload_threshold_chars']} chars")
    print(
        "  Redis:          "
        f"enabled={report['redis_enabled']}, "
        f"configured={report['redis_configured']}, "
        f"installed={report['redis_installed']}, "
        f"url={report['redis_url_redacted'] or '(unset)'}"
    )
    print(
        "  Cold archive:   "
        f"enabled={report['archive_enabled']}, "
        f"configured={report['archive_configured']}, "
        f"kms={report['kms_provider']} (configured={report['kms_configured']})"
    )
    print(
        "  Erasure cert:   "
        f"signing_configured={report['erasure_cert_signing_configured']}"
    )
    print(f"  SQLite path:    {report['sqlite_path']}")
    print(f"  MD export dir:  {report['md_export_dir']} (enabled={report['enable_md_projection']})")
    print(f"  Postgres DSN:   {report['postgres_dsn_redacted']}")
    if report["warnings"]:
        print(f"  Warnings:       {'; '.join(report['warnings'])}")
    if report["missing_requirements"]:
        print(f"  Missing:        {', '.join(report['missing_requirements'])}")
    print(f"  Ready:          {report['ready_for_mode']}")
    return 0


def _cmd_up(args: argparse.Namespace) -> int:
    cfg = _build_effective_settings(
        mode=args.mode,
        host=args.host,
        port=args.port,
        sqlite_path=args.sqlite_path,
        md_export_dir=args.md_export_dir,
        postgres_dsn=args.postgres_dsn,
    )
    report = collect_doctor_report(cfg)
    mcp_cfg = _build_mcp_config(cfg, args) if args.with_mcp else None
    _print_startup_banner(cfg, mcp_cfg=mcp_cfg, check_only=args.check_only)
    for warning in report["warnings"]:
        print(f"Warning: {warning}", file=sys.stderr)

    if args.docker_up:
        if cfg.mode != "team":
            print(
                "Error: --docker-up is only supported with --mode team.",
                file=sys.stderr,
            )
            return 2
        if not report["docker_available"]:
            print(
                "Error: 'docker' CLI not found on PATH. Install Docker or start PostgreSQL "
                "manually before running without --docker-up.",
                file=sys.stderr,
            )
            return 2

    if not report["ready_for_mode"]:
        missing_str = ", ".join(report["missing_requirements"])
        print(
            f"Error: missing required configuration or dependencies for {cfg.mode} mode: "
            f"{missing_str}. Set required MEMOHUB_* env vars or install matching uv extras.",
            file=sys.stderr,
        )
        return 2

    if args.check_only:
        print(f"Check passed: ready for {cfg.mode} mode.")
        return 0

    if args.docker_up and cfg.mode == "team":
        proc = subprocess.run(
            ["docker", "compose", "up", "-d", "--wait", "postgres"],
            check=False,
        )
        if proc.returncode != 0:
            print(
                "Error: 'docker compose up -d --wait postgres' failed with exit code "
                f"{proc.returncode}.",
                file=sys.stderr,
            )
            return 2

    if cfg.mode == "personal":
        if cfg.sqlite_path.strip() and cfg.sqlite_path != ":memory:":
            Path(cfg.sqlite_path).parent.mkdir(parents=True, exist_ok=True)
        if cfg.enable_md_projection and cfg.md_export_dir.strip():
            Path(cfg.md_export_dir).mkdir(parents=True, exist_ok=True)

    _apply_runtime_settings(cfg)
    return _run_api_and_optional_mcp(cfg, with_mcp=args.with_mcp, mcp_cfg=mcp_cfg)


def _cmd_proxy(args: argparse.Namespace) -> int:
    try:
        cfg = build_proxy_config_from_args(args)
    except (ConfigurationError, InvalidInputError, ValueError) as exc:
        sanitized = redact_secrets(str(exc), _env_fallback_secrets())
        print(f"Error: {sanitized}", file=sys.stderr)
        return 2

    print(format_proxy_banner(cfg, check_only=bool(args.check_only)))
    if args.check_only:
        print("Check passed: proxy configuration valid.")
        return 0

    uvicorn.run(create_proxy_app(cfg), host=cfg.host, port=cfg.port, reload=False)
    return 0


def _cli_host_matches_no_proxy(url: str) -> bool:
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


def _create_http_client(url: str, *, timeout: float = 60.0) -> httpx.Client:
    """Build a sync httpx.Client with loopback proxy bypass and CIDR NO_PROXY fallback."""
    host = (urlsplit(url).hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        return httpx.Client(timeout=timeout, trust_env=False)
    try:
        return httpx.Client(timeout=timeout, trust_env=True)
    except httpx.InvalidURL:
        if _cli_host_matches_no_proxy(url):
            return httpx.Client(timeout=timeout, trust_env=False)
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
            return httpx.Client(timeout=timeout, proxy=proxy_url.strip(), trust_env=False)
        return httpx.Client(timeout=timeout, trust_env=False)


def _cmd_dream(args: argparse.Namespace) -> int:
    space_id = (args.space or "").strip()
    if not space_id:
        print("Error: --space must be a non-empty space_id.", file=sys.stderr)
        return 2

    cfg = Settings()
    default_base_url = (
        os.getenv("MEMOHUB_URL") or f"http://{_loopback_connect_host(cfg.host)}:{cfg.port}"
    )
    base_url = (args.base_url if args.base_url is not None else default_base_url).strip().rstrip(
        "/"
    )
    effective_api_key = (
        args.api_key if args.api_key is not None else cfg.api_key
    ).strip()
    secrets = (
        effective_api_key,
        cfg.api_key,
        cfg.webhook_signing_secret,
        cfg.llm_api_key,
        cfg.embedding_api_key,
        cfg.judge_api_key,
        cfg.rerank_api_key,
        cfg.decision_model_api_key,
        cfg.kms_master_key,
        cfg.kms_http_token,
        cfg.archive_s3_access_key,
        cfg.archive_s3_secret_key,
        cfg.erasure_cert_signing_key,
        cfg.erasure_cert_signing_key.strip(),
        _extract_url_password(cfg.redis_url),
        *_env_fallback_secrets(),
    )

    parts = urlsplit(base_url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        safe_url = redact_secrets(redact_dsn(base_url), secrets)
        print(
            f"Error: invalid --base-url {safe_url!r}; expected http:// or https:// URL.",
            file=sys.stderr,
        )
        return 2
    if "@" in parts.netloc:
        print(
            "Error: --base-url must not contain embedded userinfo credentials.",
            file=sys.stderr,
        )
        return 2

    tenant_id = (args.tenant_id or os.getenv("MEMOHUB_TENANT_ID") or "local").strip() or "local"
    user_id = (args.user_id or os.getenv("MEMOHUB_USER_ID") or "owner").strip() or "owner"
    agent_id = (
        args.agent_id or os.getenv("MEMOHUB_AGENT_ID") or "cli-dream"
    ).strip() or "cli-dream"

    headers: dict[str, str] = {
        "X-Tenant-Id": tenant_id,
        "X-User-Id": user_id,
        "X-Agent-Id": agent_id,
    }
    if args.roles and args.roles.strip():
        headers["X-Roles"] = args.roles.strip()
    if effective_api_key:
        headers["Authorization"] = f"Bearer {effective_api_key}"

    body: dict[str, Any] = {"dry_run": bool(args.dry_run)}
    if args.min_facts is not None:
        body["min_facts"] = args.min_facts
    if args.visibility is not None:
        body["visibility"] = args.visibility

    url = f"{base_url}/v1/spaces/{quote(space_id, safe='')}/dream"
    try:
        with _create_http_client(url, timeout=60.0) as client:
            resp = client.post(url, headers=headers, json=body)
    except (httpx.HTTPError, ValueError) as exc:
        detail = redact_secrets(redact_dsn(str(exc) or type(exc).__name__), secrets)
        print(f"Error: Dream request failed: {detail}", file=sys.stderr)
        return 1

    if resp.is_error:
        raw_detail: Any = resp.text[:300]
        try:
            err_json = resp.json()
            if isinstance(err_json, dict) and "detail" in err_json:
                raw_detail = err_json["detail"]
        except ValueError:
            pass
        detail_str = (
            raw_detail
            if isinstance(raw_detail, str)
            else json.dumps(raw_detail, ensure_ascii=False)
        )
        safe_detail = redact_secrets(redact_dsn(detail_str), secrets)
        print(f"Error: HTTP {resp.status_code}: {safe_detail}", file=sys.stderr)
        return 1

    try:
        data = resp.json()
    except ValueError as exc:
        safe_detail = redact_secrets(redact_dsn(str(exc)), secrets)
        print(f"Error: invalid JSON response from server: {safe_detail}", file=sys.stderr)
        return 1

    if args.as_json:
        print(
            redact_secrets(
                json.dumps(data, ensure_ascii=False, indent=2),
                secrets,
            )
        )
        return 0

    print(f"MemoHub Dream Consolidation (space={data.get('space_id', space_id)})")
    print(f"  Dry run:       {data.get('dry_run', False)}")
    print(f"  Buckets:       {data.get('buckets_scanned', 0)} scanned")
    print(f"  Deduped L1:    {data.get('deduped_facts', 0)}")
    print(f"  Decay updated: {data.get('decay_updated', 0)}")
    print(f"  Observations:  {data.get('observations_created', 0)} created")
    print(
        f"  Skipped/Abort: {data.get('skipped_buckets', 0)} skipped, "
        f"{data.get('aborted_buckets', 0)} aborted"
    )
    for bucket in data.get("buckets", []):
        if isinstance(bucket, dict):
            obs_suffix = f" obs={bucket['observation_id']}" if bucket.get("observation_id") else ""
            print(
                f"  - [{bucket.get('visibility')}/{bucket.get('owner_scope')}] "
                f"status={bucket.get('status')} active_l1={bucket.get('active_l1_count', 0)}"
                f"{obs_suffix}"
            )
    return 0


def _cmd_archive(args: argparse.Namespace) -> int:
    space_id = (args.space or "").strip()
    if not space_id:
        print("Error: --space must be a non-empty space_id.", file=sys.stderr)
        return 2
    if args.older_than_days < 0 or args.older_than_days > 3650:
        print("Error: --older-than-days must be between 0 and 3650.", file=sys.stderr)
        return 2
    if args.limit < 1 or args.limit > 1000:
        print("Error: --limit must be between 1 and 1000.", file=sys.stderr)
        return 2
    if not math.isfinite(args.timeout) or args.timeout <= 0.0:
        print("Error: --timeout must be a positive finite number.", file=sys.stderr)
        return 2

    cfg = Settings()
    default_base_url = (
        os.getenv("MEMOHUB_URL") or f"http://{_loopback_connect_host(cfg.host)}:{cfg.port}"
    )
    base_url = (args.base_url if args.base_url is not None else default_base_url).strip().rstrip(
        "/"
    )
    effective_api_key = (args.api_key if args.api_key is not None else cfg.api_key).strip()
    extra_secrets = (
        effective_api_key,
        *_env_fallback_secrets(),
    )

    def _redact_all(raw: str) -> str:
        return redact_secrets(_sanitize_error_text(redact_dsn(raw), cfg), extra_secrets)

    try:
        parts = urlsplit(base_url)
    except ValueError:
        safe_url = _redact_all(base_url)
        print(
            f"Error: invalid --base-url {safe_url!r}; expected http:// or https:// URL.",
            file=sys.stderr,
        )
        return 2

    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        safe_url = _redact_all(base_url)
        print(
            f"Error: invalid --base-url {safe_url!r}; expected http:// or https:// URL.",
            file=sys.stderr,
        )
        return 2
    if "@" in parts.netloc:
        print(
            "Error: --base-url must not contain embedded userinfo credentials.",
            file=sys.stderr,
        )
        return 2
    try:
        port = parts.port
    except ValueError:
        print("Error: --base-url contains an invalid port.", file=sys.stderr)
        return 2
    if port is not None and not (1 <= port <= 65535):
        print("Error: --base-url port must be between 1 and 65535.", file=sys.stderr)
        return 2

    tenant_id = (args.tenant_id or os.getenv("MEMOHUB_TENANT_ID") or "local").strip() or "local"
    user_id = (args.user_id or os.getenv("MEMOHUB_USER_ID") or "owner").strip() or "owner"
    agent_id = (
        args.agent_id or os.getenv("MEMOHUB_AGENT_ID") or "cli-archive"
    ).strip() or "cli-archive"

    headers: dict[str, str] = {
        "X-Tenant-Id": tenant_id,
        "X-User-Id": user_id,
        "X-Agent-Id": agent_id,
    }
    if args.roles and args.roles.strip():
        headers["X-Roles"] = args.roles.strip()
    if effective_api_key:
        headers["Authorization"] = f"Bearer {effective_api_key}"

    body: dict[str, Any] = {
        "older_than_days": int(args.older_than_days),
        "include_offloaded": bool(args.include_offloaded),
        "limit": int(args.limit),
    }

    url = f"{base_url}/v1/spaces/{quote(space_id, safe='')}/archive"
    try:
        with _create_http_client(url, timeout=float(args.timeout)) as client:
            resp = client.post(url, headers=headers, json=body)
    except (httpx.HTTPError, ValueError) as exc:
        detail = _redact_all(str(exc) or type(exc).__name__)
        print(f"Error: Archive request failed: {detail}", file=sys.stderr)
        return 1

    if resp.is_error:
        raw_detail: Any = resp.text[:300]
        try:
            err_json = resp.json()
            if isinstance(err_json, dict) and "detail" in err_json:
                raw_detail = err_json["detail"]
        except ValueError:
            pass
        detail_str = (
            raw_detail
            if isinstance(raw_detail, str)
            else json.dumps(raw_detail, ensure_ascii=False)
        )
        safe_detail = _redact_all(detail_str)
        print(f"Error: HTTP {resp.status_code}: {safe_detail}", file=sys.stderr)
        return 1

    try:
        data = resp.json()
    except ValueError as exc:
        safe_detail = _redact_all(str(exc))
        print(f"Error: invalid JSON response from server: {safe_detail}", file=sys.stderr)
        return 1

    if args.as_json:
        print(_redact_all(json.dumps(data, ensure_ascii=False, indent=2)))
        return 0

    safe_space = _redact_all(str(data.get("space_id", space_id)))
    print(f"MemoHub Cold Archive (space={safe_space})")
    print(f"  Archive enabled: {data.get('archive_enabled', False)}")
    print(f"  Scanned sources: {data.get('scanned_sources', 0)}")
    print(f"  Archived count:  {data.get('archived_count', 0)}")
    print(f"  Skipped count:   {data.get('skipped_count', 0)}")
    print(f"  Archived bytes:  {data.get('archived_bytes', 0)}")
    return 0


def _cmd_openapi(args: argparse.Namespace) -> int:
    output = Path(args.output) if args.output else None
    payload = export_openapi_schema(output, indent=args.indent)
    if output is None:
        print(payload)
    else:
        print(f"Exported OpenAPI schema to {output}")
    return 0


def _cmd_eval(args: argparse.Namespace) -> int:
    from memohub.eval_judge import FixedJudgeClient
    from memohub.eval_runner import render_eval_markdown, resolve_dataset_path, run_benchmark

    if args.judge and not args.live:
        print(
            "Error: --judge requires --live mode (set MEMOHUB_JUDGE_API_KEY, "
            "MEMOHUB_JUDGE_BASE_URL, and MEMOHUB_JUDGE_MODEL).",
            file=sys.stderr,
        )
        return 2

    cfg: Settings | None = None
    try:
        cfg = Settings()
        judge_client = FixedJudgeClient(cfg) if args.judge else None
        dataset_path = resolve_dataset_path(
            Path(args.dataset) if args.dataset is not None else None
        )
        run_kwargs: dict[str, Any] = {"live": bool(args.live)}
        if args.judge:
            run_kwargs["judge"] = True
            run_kwargs["judge_client"] = judge_client
        if args.diagnose:
            run_kwargs["diagnose"] = True
        summary = asyncio.run(run_benchmark(dataset_path, **run_kwargs))
    except (ConfigurationError, FileNotFoundError, ValueError, RuntimeError) as exc:
        if cfg is not None:
            detail = _sanitize_error_text(str(exc), cfg)
        else:
            raw_err = str(exc)
            raw_redis = os.getenv("MEMOHUB_REDIS_URL", "")
            if raw_redis:
                raw_err = raw_err.replace(raw_redis, redact_redis_url(raw_redis))
            detail = redact_secrets(raw_err, _env_fallback_secrets())
        print(f"Error: {detail}", file=sys.stderr)
        return 2

    markdown = render_eval_markdown(summary)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(markdown, encoding="utf-8")

    if args.as_json:
        print(json.dumps(summary.model_dump(mode="json"), ensure_ascii=False, indent=2))
    else:
        print(markdown)

    return 0 if summary.gates_passed else 1


def _cmd_eval_memorybench(args: argparse.Namespace) -> int:
    from memohub.eval_memorybench import render_memorybench_markdown, run_memorybench

    cfg: Settings | None = None
    try:
        cfg = Settings()
        summary = asyncio.run(
            run_memorybench(
                args.benchmark,
                dataset_path=Path(args.dataset) if args.dataset is not None else None,
                live=bool(args.live),
                top_k=int(args.top_k),
                budget_tokens=int(args.budget_tokens),
            )
        )
    except (ConfigurationError, FileNotFoundError, ValueError, RuntimeError) as exc:
        if cfg is not None:
            detail = _sanitize_error_text(str(exc), cfg)
        else:
            detail = redact_secrets(str(exc), _env_fallback_secrets())
        print(f"Error: {detail}", file=sys.stderr)
        return 2

    markdown = render_memorybench_markdown(summary)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(markdown, encoding="utf-8")

    if args.as_json:
        print(json.dumps(summary.model_dump(mode="json"), ensure_ascii=False, indent=2))
    else:
        print(markdown)

    return 0 if summary.accuracy >= 0.0 and summary.total_questions > 0 else 1


def build_parser() -> argparse.ArgumentParser:
    """Build the MemoHub CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="memohub",
        description="MemoHub unified governable memory platform CLI",
    )
    parser.add_argument("--version", action="version", version=f"memohub {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    up_parser = subparsers.add_parser(
        "up",
        help="Start MemoHub API (and optional Streamable HTTP MCP server)",
    )
    up_parser.add_argument("--mode", choices=("personal", "team"), default=None)
    up_parser.add_argument("--host", default=None)
    up_parser.add_argument("--port", type=int, default=None)
    up_parser.add_argument("--sqlite-path", default=None)
    up_parser.add_argument("--md-export-dir", default=None)
    up_parser.add_argument("--postgres-dsn", default=None)
    up_parser.add_argument("--with-mcp", action="store_true", default=False)
    up_parser.add_argument("--mcp-host", default="127.0.0.1")
    up_parser.add_argument("--mcp-port", type=int, default=8766)
    up_parser.add_argument("--mcp-path", default="/mcp")
    up_parser.add_argument("--docker-up", action="store_true", default=False)
    up_parser.add_argument("--check-only", action="store_true", default=False)

    proxy_parser = subparsers.add_parser(
        "proxy",
        help="Start zero-code OpenAI/Anthropic LLM Proxy thin shell",
    )
    proxy_parser.add_argument("--host", default=None)
    proxy_parser.add_argument("--port", type=int, default=None)
    proxy_parser.add_argument("--memohub-url", default=None)
    proxy_parser.add_argument("--openai-upstream", default=None)
    proxy_parser.add_argument("--anthropic-upstream", default=None)
    proxy_parser.add_argument("--allowed-hosts", default=None)
    proxy_parser.add_argument("--recall-timeout-ms", type=int, default=None)
    proxy_parser.add_argument("--check-only", action="store_true", default=False)

    dream_parser = subparsers.add_parser(
        "dream",
        help="Trigger visibility-bucketed Dream consolidation via REST API (pure HTTP thin shell)",
    )
    dream_parser.add_argument(
        "--space", required=True, help="Target space_id (e.g. personal:alice)"
    )
    dream_parser.add_argument("--base-url", default=None, help="MemoHub API base URL")
    dream_parser.add_argument("--api-key", default=None, help="Optional Team Bearer API key")
    dream_parser.add_argument("--tenant-id", default=None, help="Tenant identifier header")
    dream_parser.add_argument("--user-id", default=None, help="User identifier header")
    dream_parser.add_argument("--agent-id", default=None, help="Agent identifier header")
    dream_parser.add_argument("--roles", default=None, help="Optional comma-separated roles header")
    dream_parser.add_argument("--min-facts", type=int, default=None, help="Minimum active L1 facts")
    dream_parser.add_argument(
        "--visibility",
        choices=("private", "team", "restricted", "agent"),
        default=None,
        help="Optional visibility filter",
    )
    dream_parser.add_argument("--dry-run", action="store_true", default=False)
    dream_parser.add_argument("--json", action="store_true", default=False, dest="as_json")

    archive_parser = subparsers.add_parser(
        "archive",
        help="Trigger encrypted S3/MinIO cold archive via REST API (pure HTTP thin shell)",
    )
    archive_parser.add_argument(
        "--space", required=True, help="Target space_id (e.g. team:eng)"
    )
    archive_parser.add_argument(
        "--older-than-days",
        type=int,
        default=0,
        help="Archive sources at least N days old (0 archives all eligible done sources)",
    )
    archive_parser.add_argument(
        "--include-offloaded",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include symbolically offloaded oversized logs/tool outputs (default: true)",
    )
    archive_parser.add_argument(
        "--limit",
        type=int,
        default=100,
        help="Maximum number of sources to archive in one batch (1-1000)",
    )
    archive_parser.add_argument("--base-url", default=None, help="MemoHub API base URL")
    archive_parser.add_argument("--api-key", default=None, help="Optional Team Bearer API key")
    archive_parser.add_argument("--tenant-id", default=None, help="Tenant identifier header")
    archive_parser.add_argument("--user-id", default=None, help="User identifier header")
    archive_parser.add_argument("--agent-id", default=None, help="Agent identifier header")
    archive_parser.add_argument(
        "--roles", default=None, help="Optional comma-separated roles header"
    )
    archive_parser.add_argument(
        "--timeout", type=float, default=60.0, help="HTTP request timeout in seconds"
    )
    archive_parser.add_argument("--json", action="store_true", default=False, dest="as_json")

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Inspect runtime dependencies, UTF-8 settings, and API key readiness",
    )
    doctor_parser.add_argument("--json", action="store_true", default=False, dest="as_json")
    doctor_parser.add_argument("--mode", choices=("personal", "team"), default=None)

    openapi_parser = subparsers.add_parser(
        "openapi",
        help="Export FastAPI OpenAPI 3.x schema as UTF-8 JSON",
    )
    openapi_parser.add_argument("--output", default=None)
    openapi_parser.add_argument("--indent", type=int, default=2)

    eval_parser = subparsers.add_parser(
        "eval",
        help="Run the 160-question Q1-Q20 MemoHub enterprise benchmark evaluation suite",
    )
    eval_parser.add_argument(
        "--dataset",
        default=None,
        help="Path to Q1-Q20 benchmark JSON dataset (default: evals/q1_q20_benchmark.json)",
    )
    eval_parser.add_argument("--live", action="store_true", default=False)
    eval_parser.add_argument(
        "--judge",
        action="store_true",
        default=False,
        help=(
            "Enable independent Fixed Judge semantic scoring (requires --live and "
            "MEMOHUB_JUDGE_API_KEY / MEMOHUB_JUDGE_BASE_URL / MEMOHUB_JUDGE_MODEL)"
        ),
    )
    eval_parser.add_argument(
        "--diagnose",
        action="store_true",
        default=False,
        help="Attach deterministic 4-bucket failure attribution diagnosis to JSON/Markdown output",
    )
    eval_parser.add_argument("--json", action="store_true", default=False, dest="as_json")
    eval_parser.add_argument("--output", default=None)

    mb_parser = subparsers.add_parser(
        "eval-memorybench",
        help="Run MIT MemoryBench provider adapter (LongMemEval-S / LoCoMo)",
    )
    mb_parser.add_argument(
        "--benchmark",
        choices=("longmemeval", "locomo"),
        required=True,
        help="Benchmark suite name",
    )
    mb_parser.add_argument(
        "--dataset",
        default=None,
        help="Path to benchmark JSON dataset (defaults to bundled deterministic offline sample)",
    )
    mb_parser.add_argument("--live", action="store_true", default=False)
    mb_parser.add_argument("--top-k", type=int, default=8)
    mb_parser.add_argument("--budget-tokens", type=int, default=2048)
    mb_parser.add_argument("--json", action="store_true", default=False, dest="as_json")
    mb_parser.add_argument("--output", default=None)

    fs_parser = subparsers.add_parser(
        "fs",
        help="Run cross-platform zero-kernel mem:// virtual filesystem commands (ls/tree/cat/grep)",
        add_help=False,
    )
    fs_parser.add_argument("fs_args", nargs=argparse.REMAINDER)

    grep_parser = subparsers.add_parser(
        "grep",
        help="Semantic (/recall) or exact/regex (-F/-E/-n -> /v1/uri/grep) search over mem://",
        add_help=False,
    )
    grep_parser.add_argument("grep_args", nargs=argparse.REMAINDER)

    watch_parser = subparsers.add_parser(
        "watch",
        help="Watch a local directory and incrementally sync changes via /v1/* HTTP APIs",
    )
    watch_parser.add_argument("directory", help="Local directory to watch and sync")
    watch_parser.add_argument("--space", default="personal:owner", help="Target space_id")
    watch_parser.add_argument("--connector-name", default="", help="Optional connector name")
    watch_parser.add_argument(
        "--visibility",
        choices=("private", "agent", "team", "restricted"),
        default="private",
    )
    watch_parser.add_argument("--uri-prefix", default="mem://connectors/watch")
    watch_parser.add_argument("--interval", type=float, default=2.0, help="Poll interval seconds")
    watch_parser.add_argument(
        "--once", action="store_true", default=False, help="Run a single sync scan and exit"
    )
    watch_parser.add_argument(
        "--include-media",
        action="store_true",
        default=False,
        help="Also upload images/PDF/audio via /v1/spaces/{space_id}/attachments",
    )
    watch_parser.add_argument("--base-url", default=None, help="MemoHub API base URL")
    watch_parser.add_argument("--api-key", default=None, help="Optional Team Bearer API key")
    watch_parser.add_argument("--tenant-id", default=None, help="Tenant identifier header")
    watch_parser.add_argument("--user-id", default=None, help="User identifier header")
    watch_parser.add_argument("--agent-id", default=None, help="Agent identifier header")
    watch_parser.add_argument("--roles", default=None, help="Comma-separated roles header")
    watch_parser.add_argument("--json", action="store_true", default=False, dest="as_json")

    git_parser = subparsers.add_parser(
        "ingest-git",
        help="Incrementally ingest Git commits and tracked docs/code via /v1/* HTTP APIs",
    )
    git_parser.add_argument("repo_path", metavar="repo", help="Path to local Git repository")
    git_parser.add_argument("--space", default="personal:owner", help="Target space_id")
    git_parser.add_argument("--connector-name", default="", help="Optional connector name")
    git_parser.add_argument(
        "--visibility",
        choices=("private", "agent", "team", "restricted"),
        default="private",
    )
    git_parser.add_argument("--uri-prefix", default="mem://connectors/git")
    git_parser.add_argument("--max-commits", type=int, default=50)
    git_parser.add_argument(
        "--include-files",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Also incrementally sync tracked text/code files (default: true)",
    )
    git_parser.add_argument("--base-url", default=None, help="MemoHub API base URL")
    git_parser.add_argument("--api-key", default=None, help="Optional Team Bearer API key")
    git_parser.add_argument("--tenant-id", default=None, help="Tenant identifier header")
    git_parser.add_argument("--user-id", default=None, help="User identifier header")
    git_parser.add_argument("--agent-id", default=None, help="Agent identifier header")
    git_parser.add_argument("--roles", default=None, help="Comma-separated roles header")
    git_parser.add_argument("--json", action="store_true", default=False, dest="as_json")

    sync_parser = subparsers.add_parser(
        "sync",
        help="Pure-HTTP incremental sync from GitHub (Issues/PRs/Docs) or Feishu (Drive/Wiki)",
    )
    sync_parser.add_argument(
        "--provider",
        choices=("github", "feishu"),
        required=True,
        help="External connector provider (github or feishu)",
    )
    sync_parser.add_argument(
        "--space",
        default="personal:owner",
        help="Target MemoHub space_id (default: personal:owner)",
    )
    sync_parser.add_argument("--connector-name", default="", help="Optional connector name")
    sync_parser.add_argument(
        "--visibility",
        choices=("private", "agent", "team", "restricted"),
        default="private",
    )
    sync_parser.add_argument("--uri-prefix", default="", help="Optional mem:// URI prefix")
    sync_parser.add_argument("--max-items", type=int, default=200)
    sync_parser.add_argument("--tags", default="", help="Comma-separated entity/resource tags")
    sync_parser.add_argument(
        "--api-base-url",
        default=None,
        help="Optional upstream provider API base URL override",
    )
    sync_parser.add_argument(
        "--allow-private-base-url",
        action="store_true",
        default=False,
        help="Explicitly allow private/loopback upstream API base URL (enterprise/self-hosted)",
    )
    # GitHub options
    sync_parser.add_argument("--owner", default="", help="GitHub repository owner/org")
    sync_parser.add_argument(
        "--repo",
        dest="repo_name",
        default="",
        help="GitHub repository name",
    )
    sync_parser.add_argument("--branch", default="main", help="GitHub docs branch (default: main)")
    sync_parser.add_argument(
        "--token-env",
        default="env:GITHUB_TOKEN",
        help="GitHub credential reference (strictly env:<VAR_NAME>, never plaintext)",
    )
    sync_parser.add_argument(
        "--include-issues",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    sync_parser.add_argument(
        "--include-prs",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    sync_parser.add_argument(
        "--include-docs",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    sync_parser.add_argument(
        "--doc-paths",
        default="docs/,README.md,README_EN.md",
        help="Comma-separated repo doc path prefixes to sync",
    )
    # Feishu options
    sync_parser.add_argument("--folder-token", default=None, help="Feishu Drive folder token")
    sync_parser.add_argument("--wiki-space-id", default=None, help="Feishu Wiki space ID")
    sync_parser.add_argument(
        "--app-id-env",
        default="env:FEISHU_APP_ID",
        help="Feishu App ID env ref (strictly env:<VAR_NAME>)",
    )
    sync_parser.add_argument(
        "--app-secret-env",
        default="env:FEISHU_APP_SECRET",
        help="Feishu App Secret env ref (strictly env:<VAR_NAME>)",
    )
    # Common MemoHub connection options
    sync_parser.add_argument("--base-url", default=None, help="MemoHub API base URL")
    sync_parser.add_argument("--api-key", default=None, help="Optional Team Bearer API key")
    sync_parser.add_argument("--tenant-id", default=None, help="Tenant identifier header")
    sync_parser.add_argument("--user-id", default=None, help="User identifier header")
    sync_parser.add_argument("--agent-id", default=None, help="Agent identifier header")
    sync_parser.add_argument("--roles", default=None, help="Comma-separated roles header")
    sync_parser.add_argument("--json", action="store_true", default=False, dest="as_json")

    return parser


def _build_connector_conn_cfg(args: argparse.Namespace) -> Any:
    from memohub.connectors import ConnectorConnectionConfig

    cfg = Settings()
    base_url = (
        args.base_url
        or os.getenv("MEMOHUB_URL")
        or f"http://{_loopback_connect_host(cfg.host)}:{cfg.port}"
    ).rstrip("/")
    api_key = (args.api_key if args.api_key is not None else cfg.api_key).strip()
    tenant_id = (args.tenant_id or os.getenv("MEMOHUB_TENANT_ID") or "local").strip()
    user_id = (args.user_id or os.getenv("MEMOHUB_USER_ID") or "owner").strip()
    agent_id = (args.agent_id or os.getenv("MEMOHUB_AGENT_ID") or "connector").strip()
    raw_roles = args.roles if args.roles is not None else os.getenv("MEMOHUB_ROLES", "owner")
    roles = tuple(r.strip() for r in raw_roles.split(",") if r.strip()) or ("owner",)
    return ConnectorConnectionConfig(
        base_url=base_url,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        roles=roles,
        api_key=api_key,
    )


def _cmd_watch(args: argparse.Namespace) -> int:
    from dataclasses import asdict

    from memohub.connectors import (
        DirectoryWatchConnector,
        MemoHubConnectorClient,
        WatchConfig,
    )
    from memohub.models import Visibility

    conn_cfg = _build_connector_conn_cfg(args)
    secrets = (*_env_fallback_secrets(), conn_cfg.api_key)
    watch_cfg = WatchConfig(
        root_dir=Path(args.directory),
        space_id=args.space.strip(),
        connector_name=args.connector_name.strip(),
        visibility=Visibility(args.visibility),
        uri_prefix=args.uri_prefix.strip(),
        include_media=bool(args.include_media),
    )

    async def _run() -> dict[str, Any]:
        client = MemoHubConnectorClient(conn_cfg)
        connector = DirectoryWatchConnector(client, watch_cfg)
        try:
            if args.once:
                report = await connector.sync_once()
                return asdict(report)
            reports = await connector.watch_loop(interval_s=max(0.2, float(args.interval)))
            return asdict(reports[-1]) if reports else {}
        finally:
            await client.aclose()

    try:
        payload = asyncio.run(_run())
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        safe = redact_secrets(redact_dsn(str(exc) or type(exc).__name__), secrets)
        print(f"Error: watch failed: {safe}", file=sys.stderr)
        return 1

    if args.as_json:
        print(redact_secrets(json.dumps(payload, ensure_ascii=False, indent=2), secrets))
        return 0
    print(
        f"MemoHub watch synced (connector={payload.get('connector_id')}, "
        f"scanned={payload.get('scanned_files', 0)}, "
        f"ingested={payload.get('ingested_files', 0)}, "
        f"skipped={payload.get('skipped_unchanged', 0)}, "
        f"tombstoned={payload.get('tombstoned_files', 0)})"
    )
    return 0


def _cmd_ingest_git(args: argparse.Namespace) -> int:
    from dataclasses import asdict

    from memohub.connectors import (
        GitIngestConfig,
        GitIngestConnector,
        MemoHubConnectorClient,
    )
    from memohub.models import Visibility

    conn_cfg = _build_connector_conn_cfg(args)
    secrets = (*_env_fallback_secrets(), conn_cfg.api_key)
    git_cfg = GitIngestConfig(
        repo_dir=Path(args.repo_path),
        space_id=args.space.strip(),
        connector_name=args.connector_name.strip(),
        visibility=Visibility(args.visibility),
        uri_prefix=args.uri_prefix.strip(),
        max_commits=max(1, int(args.max_commits)),
        include_files=bool(args.include_files),
    )

    async def _run() -> dict[str, Any]:
        client = MemoHubConnectorClient(conn_cfg)
        connector = GitIngestConnector(client, git_cfg)
        try:
            report = await connector.sync_once()
            return asdict(report)
        finally:
            await client.aclose()

    try:
        payload = asyncio.run(_run())
    except Exception as exc:
        safe = redact_secrets(redact_dsn(str(exc) or type(exc).__name__), secrets)
        print(f"Error: ingest-git failed: {safe}", file=sys.stderr)
        return 1

    if args.as_json:
        print(redact_secrets(json.dumps(payload, ensure_ascii=False, indent=2), secrets))
        return 0
    print(
        f"MemoHub ingest-git synced (connector={payload.get('connector_id')}, "
        f"head={str(payload.get('head_sha', ''))[:12]}, "
        f"commits={payload.get('ingested_commits', 0)}, "
        f"files={payload.get('ingested_files', 0)}, "
        f"tombstoned={payload.get('tombstoned_files', 0)})"
    )
    return 0


def _resolve_ref_env_value(ref: str) -> str:
    cleaned = (ref or "").strip()
    if cleaned.startswith("env:"):
        var_name = cleaned.split(":", 1)[1].strip()
        if var_name:
            return (os.getenv(var_name) or "").strip()
    return ""


def _cmd_sync(args: argparse.Namespace) -> int:
    from memohub.connectors import (
        FeishuSyncConfig,
        FeishuSyncConnector,
        GitHubSyncConfig,
        GitHubSyncConnector,
        MemoHubConnectorClient,
    )
    from memohub.models import Visibility

    conn_cfg = _build_connector_conn_cfg(args)
    tags = tuple(t.strip() for t in (args.tags or "").split(",") if t.strip())
    provider = args.provider
    extra_secrets: list[str] = [*_env_fallback_secrets(), conn_cfg.api_key]

    try:
        if int(args.max_items) <= 0:
            raise ValueError("--max-items must be a positive integer.")
        if provider == "github":
            raw_tok_arg = (args.token_env or "").strip()
            if raw_tok_arg and not raw_tok_arg.startswith("env:"):
                extra_secrets.append(raw_tok_arg)
            extra_secrets.append(_resolve_ref_env_value(args.token_env))
            owner = (args.owner or "").strip()
            repo_name = (args.repo_name or "").strip()
            if not owner or not repo_name:
                print(
                    "Error: --provider github requires both --owner and --repo.",
                    file=sys.stderr,
                )
                return 2
            doc_paths = tuple(
                p.strip() for p in (args.doc_paths or "").split(",") if p.strip()
            )
            gh_cfg = GitHubSyncConfig(
                owner=owner,
                repo_name=repo_name,
                space_id=args.space.strip(),
                connector_name=args.connector_name.strip(),
                visibility=Visibility(args.visibility),
                credential_ref=raw_tok_arg,
                api_base_url=(args.api_base_url or "https://api.github.com").strip(),
                include_issues=bool(args.include_issues),
                include_prs=bool(args.include_prs),
                include_docs=bool(args.include_docs),
                doc_paths=doc_paths,
                branch=args.branch.strip() or "main",
                max_items=int(args.max_items),
                tags=tags,
                allow_private_base_url=bool(args.allow_private_base_url),
                uri_prefix=args.uri_prefix.strip(),
            )

            async def _run_sync() -> dict[str, Any]:
                async with MemoHubConnectorClient(conn_cfg) as client:
                    async with GitHubSyncConnector(client, gh_cfg) as connector:
                        report = await connector.sync_once()
                        return report.to_dict()
        else:
            raw_app_id_arg = (args.app_id_env or "").strip()
            raw_app_sec_arg = (args.app_secret_env or "").strip()
            if raw_app_id_arg and not raw_app_id_arg.startswith("env:"):
                extra_secrets.append(raw_app_id_arg)
            if raw_app_sec_arg and not raw_app_sec_arg.startswith("env:"):
                extra_secrets.append(raw_app_sec_arg)
            extra_secrets.append(_resolve_ref_env_value(args.app_id_env))
            extra_secrets.append(_resolve_ref_env_value(args.app_secret_env))
            fs_cfg = FeishuSyncConfig(
                space_id=args.space.strip(),
                connector_name=args.connector_name.strip(),
                visibility=Visibility(args.visibility),
                app_id_ref=raw_app_id_arg,
                app_secret_ref=raw_app_sec_arg,
                api_base_url=(args.api_base_url or "https://open.feishu.cn").strip(),
                folder_token=(args.folder_token or "").strip() or None,
                wiki_space_id=(args.wiki_space_id or "").strip() or None,
                max_items=int(args.max_items),
                tags=tags,
                allow_private_base_url=bool(args.allow_private_base_url),
                uri_prefix=args.uri_prefix.strip(),
            )

            async def _run_sync() -> dict[str, Any]:
                async with MemoHubConnectorClient(conn_cfg) as client:
                    async with FeishuSyncConnector(client, fs_cfg) as connector:
                        report = await connector.sync_once()
                        return report.to_dict()

        payload = asyncio.run(_run_sync())
    except (ConfigurationError, InvalidInputError, ValueError) as exc:
        safe = redact_secrets(redact_dsn(str(exc) or type(exc).__name__), tuple(extra_secrets))
        print(f"Error: sync configuration failed: {safe}", file=sys.stderr)
        return 2
    except Exception as exc:
        safe = redact_secrets(redact_dsn(str(exc) or type(exc).__name__), tuple(extra_secrets))
        print(f"Error: sync ({provider}) failed: {safe}", file=sys.stderr)
        return 1

    secrets_tuple = tuple(extra_secrets)
    if args.as_json:
        print(redact_secrets(json.dumps(payload, ensure_ascii=False, indent=2), secrets_tuple))
        return 0
    print(
        f"MemoHub sync ({provider}) completed (connector={payload.get('connector_id')}, "
        f"ingested={payload.get('ingested', 0)}, "
        f"updated={payload.get('updated', 0)}, "
        f"skipped={payload.get('skipped', 0)}, "
        f"tombstoned={payload.get('tombstoned', 0)}, "
        f"errors={len(payload.get('errors', []))})"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning an integer process exit code."""
    _configure_utf8_stdio()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] in {"fs", "grep"}:
        from memohub.bash_shell import main as bash_shell_main

        if raw_argv[0] == "fs":
            return bash_shell_main(raw_argv[1:])
        return bash_shell_main(["grep", *raw_argv[1:]])
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    if args.command == "up":
        return _cmd_up(args)
    if args.command == "proxy":
        return _cmd_proxy(args)
    if args.command == "dream":
        return _cmd_dream(args)
    if args.command == "archive":
        return _cmd_archive(args)
    if args.command == "doctor":
        return _cmd_doctor(args)
    if args.command == "openapi":
        return _cmd_openapi(args)
    if args.command == "eval":
        return _cmd_eval(args)
    if args.command == "eval-memorybench":
        return _cmd_eval_memorybench(args)
    if args.command == "watch":
        return _cmd_watch(args)
    if args.command == "ingest-git":
        return _cmd_ingest_git(args)
    if args.command == "sync":
        return _cmd_sync(args)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())

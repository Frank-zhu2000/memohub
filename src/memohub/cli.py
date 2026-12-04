"""One-command operational CLI launcher and diagnostics for MemoHub."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import importlib.util
import json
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
from urllib.parse import urlsplit, urlunsplit

import uvicorn

from memohub import __version__
from memohub.config import Settings
from memohub.exceptions import ConfigurationError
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
    """Mask userinfo or keyword password in a PostgreSQL DSN without touching host/path."""
    raw = dsn.strip()
    if not raw:
        return dsn
    if "://" not in raw:
        return _LIBPQ_PASSWORD_RE.sub(r"\1***", dsn)

    parts = urlsplit(raw)
    if "@" not in parts.netloc:
        return dsn
    userinfo, hostport = parts.netloc.rsplit("@", 1)
    if ":" not in userinfo:
        return dsn
    username, _password = userinfo.split(":", 1)
    redacted_netloc = f"{username}:***@{hostport}"
    return urlunsplit((parts.scheme, redacted_netloc, parts.path, parts.query, parts.fragment))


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

    if not llm_ok:
        missing.append("MEMOHUB_LLM_API_KEY")
    if not emb_ok:
        missing.append("MEMOHUB_EMBEDDING_API_KEY")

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
    for secret in (
        cfg.api_key,
        cfg.llm_api_key,
        cfg.embedding_api_key,
        cfg.judge_api_key,
        cfg.rerank_api_key,
    ):
        if secret:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    if cfg.postgres_dsn:
        sanitized = sanitized.replace(cfg.postgres_dsn, redact_dsn(cfg.postgres_dsn))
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
    except (ConfigurationError, ValueError) as exc:
        sanitized = redact_secrets(
            str(exc),
            (
                os.getenv("MEMOHUB_PROXY_API_KEY", ""),
                os.getenv("MEMOHUB_API_KEY", ""),
                os.getenv("MEMOHUB_LLM_API_KEY", ""),
                os.getenv("MEMOHUB_EMBEDDING_API_KEY", ""),
                os.getenv("MEMOHUB_JUDGE_API_KEY", ""),
                os.getenv("MEMOHUB_RERANK_API_KEY", ""),
            ),
        )
        print(f"Error: {sanitized}", file=sys.stderr)
        return 2

    print(format_proxy_banner(cfg, check_only=bool(args.check_only)))
    if args.check_only:
        print("Check passed: proxy configuration valid.")
        return 0

    uvicorn.run(create_proxy_app(cfg), host=cfg.host, port=cfg.port, reload=False)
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
        if args.judge:
            summary = asyncio.run(
                run_benchmark(
                    dataset_path,
                    live=bool(args.live),
                    judge=True,
                    judge_client=judge_client,
                )
            )
        else:
            summary = asyncio.run(run_benchmark(dataset_path, live=bool(args.live)))
    except (ConfigurationError, FileNotFoundError, ValueError, RuntimeError) as exc:
        if cfg is not None:
            detail = _sanitize_error_text(str(exc), cfg)
        else:
            detail = redact_secrets(
                str(exc),
                (
                    os.getenv("MEMOHUB_API_KEY", ""),
                    os.getenv("MEMOHUB_LLM_API_KEY", ""),
                    os.getenv("MEMOHUB_EMBEDDING_API_KEY", ""),
                    os.getenv("MEMOHUB_JUDGE_API_KEY", ""),
                    os.getenv("MEMOHUB_RERANK_API_KEY", ""),
                ),
            )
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
        help="Run the 64-question Q1-Q8 MemoHub benchmark evaluation suite",
    )
    eval_parser.add_argument(
        "--dataset",
        default=None,
        help="Path to Q1-Q8 benchmark JSON dataset (default: evals/q1_q8_benchmark.json)",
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
    eval_parser.add_argument("--json", action="store_true", default=False, dest="as_json")
    eval_parser.add_argument("--output", default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning an integer process exit code."""
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "up":
        return _cmd_up(args)
    if args.command == "proxy":
        return _cmd_proxy(args)
    if args.command == "doctor":
        return _cmd_doctor(args)
    if args.command == "openapi":
        return _cmd_openapi(args)
    if args.command == "eval":
        return _cmd_eval(args)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())

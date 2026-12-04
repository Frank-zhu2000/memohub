"""Week 4 Task 1 TDD tests: One-command MemoHub CLI (up, doctor, openapi)."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import memohub.api.app as app_module
from memohub import cli
from memohub.config import Settings

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = REPO_ROOT / "src" / "memohub" / "cli.py"


@pytest.fixture(autouse=True)
def _restore_app_singleton_state() -> Any:
    """Restore app_module.settings and _engine after CLI tests mutate runtime config."""
    snapshot = app_module.settings.model_dump()
    prev_engine = app_module._engine
    try:
        yield
    finally:
        for field_name in Settings.model_fields:
            setattr(app_module.settings, field_name, snapshot[field_name])
        app_module._engine = prev_engine


def _isolate_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    llm_key: str = "sk-test-llm",
    emb_key: str = "sk-test-emb",
    api_key: str = "",
    postgres_dsn: str = "postgresql://memohub:pg-secret-pw@127.0.0.1:5432/memohub",
    judge_key: str = "",
    judge_base_url: str = "",
    judge_model: str = "",
    enable_rerank: bool = False,
    rerank_key: str = "",
    rerank_base_url: str = "",
    rerank_model: str = "",
) -> None:
    """Isolate working dir from any local .env and set deterministic MEMOHUB_* env vars."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMOHUB_MODE", "personal")
    monkeypatch.setenv("MEMOHUB_HOST", "127.0.0.1")
    monkeypatch.setenv("MEMOHUB_PORT", "8765")
    monkeypatch.setenv("MEMOHUB_SQLITE_PATH", str(tmp_path / "data" / "memohub.db"))
    monkeypatch.setenv("MEMOHUB_MD_EXPORT_DIR", str(tmp_path / "data" / "markdown_view"))
    monkeypatch.setenv("MEMOHUB_ENABLE_MD_PROJECTION", "true")
    monkeypatch.setenv("MEMOHUB_LLM_API_KEY", llm_key)
    monkeypatch.setenv("MEMOHUB_EMBEDDING_API_KEY", emb_key)
    monkeypatch.setenv("MEMOHUB_API_KEY", api_key)
    monkeypatch.setenv("MEMOHUB_POSTGRES_DSN", postgres_dsn)
    monkeypatch.setenv("MEMOHUB_JUDGE_API_KEY", judge_key)
    monkeypatch.setenv("MEMOHUB_JUDGE_BASE_URL", judge_base_url)
    monkeypatch.setenv("MEMOHUB_JUDGE_MODEL", judge_model)
    monkeypatch.delenv("MEMOHUB_JUDGE_TIMEOUT_S", raising=False)
    monkeypatch.setenv("MEMOHUB_ENABLE_RERANK", "true" if enable_rerank else "false")
    monkeypatch.setenv("MEMOHUB_RERANK_API_KEY", rerank_key)
    monkeypatch.setenv("MEMOHUB_RERANK_BASE_URL", rerank_base_url)
    monkeypatch.setenv("MEMOHUB_RERANK_MODEL", rerank_model)
    monkeypatch.delenv("MEMOHUB_RERANK_TIMEOUT_S", raising=False)


def test_redact_dsn_masks_password_only() -> None:
    assert cli.redact_dsn("postgresql://memohub:s3cr3t@127.0.0.1:5432/memohub") == (
        "postgresql://memohub:***@127.0.0.1:5432/memohub"
    )
    assert cli.redact_dsn("postgresql://memohub@127.0.0.1:5432/memohub") == (
        "postgresql://memohub@127.0.0.1:5432/memohub"
    )
    assert cli.redact_dsn("postgresql://127.0.0.1:5432/memohub?sslmode=require") == (
        "postgresql://127.0.0.1:5432/memohub?sslmode=require"
    )
    assert cli.redact_dsn("postgresql://user:p%40ss@[::1]:5432/memohub?sslmode=require") == (
        "postgresql://user:***@[::1]:5432/memohub?sslmode=require"
    )
    assert cli.redact_dsn("host=127.0.0.1 user=memohub password=s3cr3t dbname=memohub") == (
        "host=127.0.0.1 user=memohub password=*** dbname=memohub"
    )
    assert cli.redact_dsn("host=127.0.0.1 user=memohub password='my secret' dbname=memohub") == (
        "host=127.0.0.1 user=memohub password=*** dbname=memohub"
    )
    assert cli.redact_dsn(
        'host=127.0.0.1 user=memohub password="my \\"quoted\\" secret" dbname=memohub'
    ) == ("host=127.0.0.1 user=memohub password=*** dbname=memohub")
    assert cli.redact_dsn(
        "host=127.0.0.1 user=memohub password='it\\'s secret' dbname=memohub"
    ) == ("host=127.0.0.1 user=memohub password=*** dbname=memohub")


def test_cli_doctor_json_never_leaks_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify doctor --json reports booleans/versions and never leaks raw secrets."""
    llm_secret = "sk-llm-ultra-secret-token-991"
    emb_secret = "sk-emb-ultra-secret-token-882"
    team_secret = "team-bearer-ultra-secret-773"
    pg_secret = "pg-pass-ultra-secret-664"
    _isolate_env(
        monkeypatch,
        tmp_path,
        llm_key=llm_secret,
        emb_key=emb_secret,
        api_key=team_secret,
        postgres_dsn=f"postgresql://memohub:{pg_secret}@db.internal:5432/memohub",
    )

    rc = cli.main(["doctor", "--json"])
    assert rc == 0
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    for secret in (llm_secret, emb_secret, team_secret, pg_secret):
        assert secret not in combined

    report = json.loads(captured.out)
    assert report["mode"] == "personal"
    assert isinstance(report["python_version"], str) and report["python_version"]
    assert isinstance(report["utf8_mode"], bool)
    assert report["sqlite_vec_loadable"] is True
    assert report["jieba_installed"] is True
    assert report["mcp_installed"] is True
    assert isinstance(report["psycopg_installed"], bool)
    assert isinstance(report["pgvector_installed"], bool)
    assert isinstance(report["docker_available"], bool)
    assert report["llm_api_key_configured"] is True
    assert report["embedding_api_key_configured"] is True
    assert report["team_api_key_configured"] is True
    assert report["postgres_dsn_redacted"] == "postgresql://memohub:***@db.internal:5432/memohub"
    assert report["ready_for_mode"] is True

    # Human-readable doctor output must also redact secrets and include team check
    rc_team = cli.main(["doctor", "--mode", "team"])
    assert rc_team == 0
    team_out = capsys.readouterr()
    for secret in (llm_secret, emb_secret, team_secret, pg_secret):
        assert secret not in (team_out.out + team_out.err)
    assert "postgresql://memohub:***@db.internal:5432/memohub" in team_out.out

    # Missing keys flips ready_for_mode to False
    monkeypatch.setenv("MEMOHUB_LLM_API_KEY", "")
    monkeypatch.setenv("MEMOHUB_EMBEDDING_API_KEY", "   ")
    assert cli.main(["doctor", "--json"]) == 0
    missing_report = json.loads(capsys.readouterr().out)
    assert missing_report["llm_api_key_configured"] is False
    assert missing_report["embedding_api_key_configured"] is False
    assert missing_report["ready_for_mode"] is False
    assert "MEMOHUB_LLM_API_KEY" in missing_report["missing_requirements"]
    assert "MEMOHUB_EMBEDDING_API_KEY" in missing_report["missing_requirements"]

    # Missing jieba dependency flips ready_for_mode to False
    monkeypatch.setenv("MEMOHUB_LLM_API_KEY", llm_secret)
    monkeypatch.setenv("MEMOHUB_EMBEDDING_API_KEY", emb_secret)
    monkeypatch.setattr(cli.importlib.util, "find_spec", lambda _name: None)
    assert cli.main(["doctor", "--json"]) == 0
    missing_dep_report = json.loads(capsys.readouterr().out)
    assert missing_dep_report["jieba_installed"] is False
    assert missing_dep_report["sqlite_vec_loadable"] is False
    assert missing_dep_report["ready_for_mode"] is False
    assert "jieba" in missing_dep_report["missing_requirements"]


def test_cli_up_check_only_personal_and_team_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `memohub up --mode personal|team --check-only` and `--docker-up` without docker."""
    pg_secret = "team-pg-secret-555"
    team_secret = "team-api-secret-444"
    llm_secret = "sk-llm-secret-333"
    emb_secret = "sk-emb-secret-222"
    _isolate_env(
        monkeypatch,
        tmp_path,
        llm_key=llm_secret,
        emb_key=emb_secret,
        api_key=team_secret,
        postgres_dsn=f"postgresql://memohub:{pg_secret}@127.0.0.1:5432/memohub",
    )

    sqlite_target = tmp_path / "never_created" / "memohub.db"
    md_target = tmp_path / "never_created_md"
    rc_ok = cli.main(
        [
            "up",
            "--mode",
            "personal",
            "--sqlite-path",
            str(sqlite_target),
            "--md-export-dir",
            str(md_target),
            "--check-only",
        ]
    )
    assert rc_ok == 0
    out_ok = capsys.readouterr()
    assert not sqlite_target.parent.exists()
    assert not md_target.exists()
    for secret in (pg_secret, team_secret, llm_secret, emb_secret):
        assert secret not in (out_ok.out + out_ok.err)

    # Missing LLM/Embedding keys -> exit 2 with actionable error
    monkeypatch.setenv("MEMOHUB_LLM_API_KEY", "")
    rc_missing = cli.main(["up", "--mode", "personal", "--check-only"])
    assert rc_missing == 2
    out_missing = capsys.readouterr()
    assert "MEMOHUB_LLM_API_KEY" in (out_missing.out + out_missing.err)

    # Team mode --check-only validates Team config & masks PG password
    monkeypatch.setenv("MEMOHUB_LLM_API_KEY", llm_secret)
    team_specs = {"psycopg", "pgvector", "jieba", "mcp", "sqlite_vec"}
    monkeypatch.setattr(
        cli.importlib.util,
        "find_spec",
        lambda name: object() if name in team_specs else None,
    )
    rc_team = cli.main(["up", "--mode", "team", "--check-only"])
    assert rc_team == 0
    out_team = capsys.readouterr()
    combined_team = out_team.out + out_team.err
    assert "postgresql://memohub:***@127.0.0.1:5432/memohub" in combined_team
    for secret in (pg_secret, team_secret, llm_secret, emb_secret):
        assert secret not in combined_team

    # --docker-up in personal mode exits cleanly with exit 2
    rc_personal_docker = cli.main(["up", "--mode", "personal", "--docker-up", "--check-only"])
    assert rc_personal_docker == 2
    assert "team" in capsys.readouterr().err.lower()

    # --docker-up without docker CLI exits cleanly with exit 2 and actionable message
    monkeypatch.setattr(cli.shutil, "which", lambda _cmd: None)
    rc_no_docker = cli.main(["up", "--mode", "team", "--docker-up", "--check-only"])
    assert rc_no_docker == 2
    err_no_docker = capsys.readouterr().err
    assert "docker" in err_no_docker.lower()

    # --docker-up when docker compose fails returns exit 2 cleanly
    monkeypatch.setattr(cli.shutil, "which", lambda _cmd: "docker")
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1),
    )
    rc_docker_fail = cli.main(["up", "--mode", "team", "--docker-up"])
    assert rc_docker_fail == 2
    assert "docker compose" in capsys.readouterr().err.lower()


def test_cli_up_launch_applies_overrides_and_optional_mcp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `memohub up` creates dirs, applies overrides, and launches API + optional MCP."""
    _isolate_env(monkeypatch, tmp_path, api_key="team-token-xyz")

    sqlite_file = tmp_path / "中文数据" / "sub" / "memohub.db"
    md_dir = tmp_path / "中文数据" / "markdown_view"

    uvicorn_runs: list[tuple[Any, str, int, bool]] = []
    uvicorn_configs: list[tuple[Any, str, int]] = []
    server_run_calls: list[Any] = []

    def fake_uvicorn_run(app_target: Any, *, host: str, port: int, reload: bool = False) -> None:
        uvicorn_runs.append((app_target, host, port, reload))

    class FakeConfig:
        def __init__(self, app_obj: Any, *, host: str, port: int, **_kwargs: Any) -> None:
            self.app = app_obj
            self.host = host
            self.port = port
            uvicorn_configs.append((app_obj, host, port))

    class FakeServer:
        def __init__(self, config: FakeConfig) -> None:
            self.config = config
            self.should_exit = False

        def run(self) -> None:
            server_run_calls.append((self.config.host, self.config.port))

    monkeypatch.setattr(cli.uvicorn, "run", fake_uvicorn_run)
    monkeypatch.setattr(cli.uvicorn, "Config", FakeConfig)
    monkeypatch.setattr(cli.uvicorn, "Server", FakeServer)

    app_module._engine = object()  # type: ignore[assignment]
    rc = cli.main(
        [
            "up",
            "--mode",
            "personal",
            "--host",
            "127.0.0.1",
            "--port",
            "8777",
            "--sqlite-path",
            str(sqlite_file),
            "--md-export-dir",
            str(md_dir),
            "--with-mcp",
            "--mcp-port",
            "8778",
        ]
    )
    assert rc == 0
    assert sqlite_file.parent.is_dir()
    assert md_dir.is_dir()
    assert app_module.settings.mode == "personal"
    assert app_module.settings.host == "127.0.0.1"
    assert app_module.settings.port == 8777
    assert app_module.settings.sqlite_path == str(sqlite_file)
    assert app_module.settings.md_export_dir == str(md_dir)
    assert app_module._engine is None
    assert uvicorn_runs == [("memohub.api.app:app", "127.0.0.1", 8777, False)]
    assert len(uvicorn_configs) == 1
    mcp_app, mcp_host, mcp_port = uvicorn_configs[0]
    assert mcp_host == "127.0.0.1"
    assert mcp_port == 8778
    assert server_run_calls == [("127.0.0.1", 8778)]
    banner = capsys.readouterr().out
    assert "http://127.0.0.1:8777" in banner
    assert "http://127.0.0.1:8778/mcp" in banner
    assert "team-token-xyz" not in banner

    # Team mode (host=0.0.0.0) must default MCP host to 127.0.0.1:8766 and enforce Bearer auth
    uvicorn_runs.clear()
    uvicorn_configs.clear()
    server_run_calls.clear()
    real_find_spec = importlib.util.find_spec
    team_only_specs = {"psycopg", "pgvector", "jieba", "mcp"}
    monkeypatch.setattr(
        cli.importlib.util,
        "find_spec",
        lambda name: object() if name in team_only_specs else real_find_spec(name),
    )
    docker_cmds: list[list[str]] = []
    monkeypatch.setattr(cli.shutil, "which", lambda _cmd: "docker")

    def fake_subprocess_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        docker_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(cli.subprocess, "run", fake_subprocess_run)

    captured_mcp_cfgs: list[Any] = []
    orig_build_http = cli.build_streamable_http_app

    def spy_build_http(mcp_cfg: Any, **kwargs: Any) -> Any:
        captured_mcp_cfgs.append(mcp_cfg)
        return orig_build_http(mcp_cfg, **kwargs)

    monkeypatch.setattr(cli, "build_streamable_http_app", spy_build_http)

    rc_team = cli.main(
        [
            "up",
            "--mode",
            "team",
            "--host",
            "0.0.0.0",
            "--port",
            "8777",
            "--docker-up",
            "--with-mcp",
        ]
    )
    assert rc_team == 0
    assert docker_cmds == [["docker", "compose", "up", "-d", "--wait", "postgres"]]
    assert uvicorn_runs == [("memohub.api.app:app", "0.0.0.0", 8777, False)]
    assert len(captured_mcp_cfgs) == 1
    assert captured_mcp_cfgs[0].base_url == "http://127.0.0.1:8777"
    assert captured_mcp_cfgs[0].api_key == "team-token-xyz"
    assert captured_mcp_cfgs[0].host == "127.0.0.1"
    assert captured_mcp_cfgs[0].port == 8766
    assert captured_mcp_cfgs[0].path == "/mcp"

    team_mcp_app, team_mcp_host, team_mcp_port = uvicorn_configs[0]
    assert team_mcp_host == "127.0.0.1"
    assert team_mcp_port == 8766

    # Verify the MCP Streamable HTTP app enforces Bearer auth in team mode
    import anyio

    async def _probe_auth() -> int:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=team_mcp_app),
            base_url="http://127.0.0.1:8766",
        ) as client:
            resp = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            )
            return resp.status_code

    assert anyio.run(_probe_auth) == 401

    # Without --with-mcp, only API uvicorn.run is invoked
    uvicorn_runs.clear()
    uvicorn_configs.clear()
    rc_api_only = cli.main(["up", "--mode", "personal", "--port", "8790"])
    assert rc_api_only == 0
    assert uvicorn_runs == [("memohub.api.app:app", "127.0.0.1", 8790, False)]
    assert uvicorn_configs == []


@pytest.mark.parametrize(
    "startup_exc",
    [
        OSError("Address already in use (secret=mcp-startup-secret)"),
        SystemExit(1),
    ],
)
def test_cli_up_with_mcp_startup_failure_aborts_without_launching_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    startup_exc: BaseException,
) -> None:
    """Immediate MCP startup failure must return non-zero and skip API uvicorn.run."""
    _isolate_env(monkeypatch, tmp_path, api_key="mcp-startup-secret")
    api_runs: list[Any] = []

    def fake_uvicorn_run(*args: Any, **kwargs: Any) -> None:
        api_runs.append((args, kwargs))

    class FailingConfig:
        def __init__(self, app_obj: Any, *, host: str, port: int, **_kwargs: Any) -> None:
            self.app = app_obj
            self.host = host
            self.port = port

    class FailingServer:
        def __init__(self, config: FailingConfig) -> None:
            self.config = config
            self.started = False
            self.should_exit = False
            self.force_exit = False

        def run(self) -> None:
            raise startup_exc

    monkeypatch.setattr(cli.uvicorn, "run", fake_uvicorn_run)
    monkeypatch.setattr(cli.uvicorn, "Config", FailingConfig)
    monkeypatch.setattr(cli.uvicorn, "Server", FailingServer)

    rc = cli.main(["up", "--mode", "personal", "--with-mcp"])
    assert rc == 1
    assert api_runs == []
    captured = capsys.readouterr()
    assert "mcp" in captured.err.lower()
    assert "mcp-startup-secret" not in (captured.out + captured.err)


def test_cli_up_with_mcp_shutdown_sets_force_exit_when_thread_stalls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown must escalate to force_exit=True if MCP thread stays alive past graceful join."""
    import time

    _isolate_env(monkeypatch, tmp_path)
    created_servers: list[Any] = []

    class HangingShutdownConfig:
        def __init__(self, app_obj: Any, *, host: str, port: int, **_kwargs: Any) -> None:
            self.app = app_obj
            self.host = host
            self.port = port

    class HangingShutdownServer:
        def __init__(self, config: HangingShutdownConfig) -> None:
            self.config = config
            self.started = False
            self.should_exit = False
            self.force_exit = False
            created_servers.append(self)

        def run(self) -> None:
            self.started = True
            deadline = time.monotonic() + 2.0
            while not self.force_exit and time.monotonic() < deadline:
                time.sleep(0.01)

    monkeypatch.setattr(cli, "_MCP_GRACEFUL_TIMEOUT_S", 0.05)
    monkeypatch.setattr(cli, "_MCP_FORCE_TIMEOUT_S", 1.0)
    monkeypatch.setattr(cli.uvicorn, "run", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli.uvicorn, "Config", HangingShutdownConfig)
    monkeypatch.setattr(cli.uvicorn, "Server", HangingShutdownServer)

    rc = cli.main(["up", "--mode", "personal", "--with-mcp"])
    assert rc == 0
    assert len(created_servers) == 1
    assert created_servers[0].should_exit is True
    assert created_servers[0].force_exit is True


def test_cli_openapi_exports_valid_utf8_json_and_entry_point(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `memohub openapi --output <chinese_dir>/openapi.json` and console entry point."""
    out_file = tmp_path / "中文输出目录" / "openapi.json"
    rc = cli.main(["openapi", "--output", str(out_file), "--indent", "2"])
    assert rc == 0
    assert out_file.is_file()
    raw = out_file.read_text(encoding="utf-8")
    doc = json.loads(raw)
    assert doc["openapi"].startswith("3.")
    assert "/health" in doc["paths"]
    assert "/v1/spaces/{space_id}/retain" in doc["paths"]
    assert "/compat/mem0/v1/memories" in doc["paths"]
    export_out = capsys.readouterr().out
    assert "Exported OpenAPI schema" in export_out

    # Stdout export when --output omitted
    assert cli.main(["openapi"]) == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["info"]["title"] == doc["info"]["title"]

    # Week 4 Task 3 wired `eval` subcommand cleanly
    parser = cli.build_parser()
    eval_ns = parser.parse_args(["eval"])
    assert eval_ns.command == "eval"
    assert eval_ns.live is False
    assert eval_ns.as_json is False
    assert eval_ns.output is None

    # Thin-shell AST boundary check on src/memohub/cli.py
    tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"), filename=str(CLI_PATH))
    forbidden_prefixes = (
        "memohub.storage",
        "memohub.core",
        "sqlite3",
        "sqlite_vec",
        "psycopg",
        "redis",
        "jieba",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden_prefixes), (
                    f"Forbidden import {alias.name!r} in cli.py"
                )
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith(forbidden_prefixes), (
                f"Forbidden import from {mod!r} in cli.py"
            )
        elif isinstance(node, ast.Attribute):
            assert node.attr != "repo", "cli.py must not access .repo directly"

    # Console script installed in .venv
    exe_name = "memohub.exe" if sys.platform == "win32" else "memohub"
    script_path = Path(sys.executable).with_name(exe_name)
    assert script_path.is_file(), f"Console script not installed at {script_path}"
    proc = subprocess.run(
        [str(script_path), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONUTF8": "1"},
        check=False,
    )
    assert proc.returncode == 0
    assert "up" in proc.stdout
    assert "proxy" in proc.stdout
    assert "dream" in proc.stdout
    assert "doctor" in proc.stdout
    assert "openapi" in proc.stdout
    assert "eval" in proc.stdout


def test_cli_up_emits_doctor_warnings_to_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `memohub up` surfaces all doctor warnings (missing MEMOHUB_API_KEY / PYTHONUTF8)."""
    _isolate_env(monkeypatch, tmp_path, api_key="   ")
    specs = {"psycopg", "pgvector", "jieba", "mcp", "sqlite_vec"}
    monkeypatch.setattr(
        cli.importlib.util,
        "find_spec",
        lambda name: object() if name in specs else None,
    )
    monkeypatch.setattr(cli.uvicorn, "run", lambda *_a, **_kw: None)

    # 1. Team mode without MEMOHUB_API_KEY surfaces warning in --check-only and normal startup
    rc_check = cli.main(["up", "--mode", "team", "--check-only"])
    assert rc_check == 0
    err_check = capsys.readouterr().err
    assert "Warning: MEMOHUB_API_KEY is not set; team Bearer auth is disabled." in err_check

    rc_up = cli.main(["up", "--mode", "team"])
    assert rc_up == 0
    err_up = capsys.readouterr().err
    assert "Warning: MEMOHUB_API_KEY is not set; team Bearer auth is disabled." in err_up

    # 2. Missing PYTHONUTF8=1 / utf8_mode surfaces UTF-8 warning to stderr
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    with monkeypatch.context() as mp:
        mp.setattr(cli.sys, "flags", SimpleNamespace(utf8_mode=0))
        rc_utf8 = cli.main(["up", "--mode", "personal", "--check-only"])
    assert rc_utf8 == 0
    err_utf8 = capsys.readouterr().err
    assert (
        "Warning: PYTHONUTF8=1 is recommended on Windows for UTF-8 path and stdio safety."
        in err_utf8
    )


def test_cli_proxy_check_only_ssrf_rejection_redaction_and_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `memohub proxy` preflight check, SSRF exit-2 rejection, redaction, and launch."""
    proxy_secret = "mh-proxy-super-secret-999"
    core_secret = "mh-core-super-secret-888"
    llm_secret = "sk-llm-super-secret-777"
    emb_secret = "sk-emb-super-secret-666"
    _isolate_env(
        monkeypatch,
        tmp_path,
        llm_key=llm_secret,
        emb_key=emb_secret,
        api_key=core_secret,
    )
    monkeypatch.setenv("MEMOHUB_PROXY_API_KEY", proxy_secret)
    monkeypatch.delenv("MEMOHUB_PROXY_ALLOWED_UPSTREAM_HOSTS", raising=False)
    monkeypatch.delenv("MEMOHUB_PROXY_OPENAI_UPSTREAM", raising=False)
    monkeypatch.delenv("MEMOHUB_PROXY_ANTHROPIC_UPSTREAM", raising=False)

    # 1. Valid configuration with explicit allowlist -> exit 0, sanitized banner, zero secret leaks
    rc_ok = cli.main(
        [
            "proxy",
            "--host",
            "127.0.0.1",
            "--port",
            "8767",
            "--memohub-url",
            "http://127.0.0.1:8765",
            "--openai-upstream",
            "https://api.openai.com/v1",
            "--anthropic-upstream",
            "https://api.anthropic.com",
            "--allowed-hosts",
            "api.openai.com,api.anthropic.com",
            "--recall-timeout-ms",
            "180",
            "--check-only",
        ]
    )
    assert rc_ok == 0
    out_ok = capsys.readouterr()
    combined_ok = out_ok.out + out_ok.err
    assert "Check passed: proxy configuration valid." in out_ok.out
    assert "http://127.0.0.1:8767" in out_ok.out
    assert "https://api.openai.com/v1" in out_ok.out
    assert "https://api.anthropic.com" in out_ok.out
    assert "180ms" in out_ok.out
    for secret in (proxy_secret, core_secret, llm_secret, emb_secret):
        assert secret not in combined_ok

    # 2. SSRF non-allowlisted upstream host -> exit 2 and zero secret leakage
    rc_ssrf = cli.main(
        [
            "proxy",
            "--openai-upstream",
            "https://evil.internal/v1",
            "--allowed-hosts",
            "api.openai.com,api.anthropic.com",
            "--check-only",
        ]
    )
    assert rc_ssrf == 2
    out_ssrf = capsys.readouterr()
    assert "openai_upstream" in out_ssrf.err
    for secret in (proxy_secret, core_secret, llm_secret, emb_secret):
        assert secret not in (out_ssrf.out + out_ssrf.err)

    # 3. Malformed / embedded-secret upstream URL -> exit 2 and never echoes secret
    embedded_pw = "embedded-url-pass-555"
    rc_bad_url = cli.main(
        [
            "proxy",
            "--openai-upstream",
            f"https://user:{embedded_pw}@api.openai.com/v1",
            "--check-only",
        ]
    )
    assert rc_bad_url == 2
    out_bad = capsys.readouterr()
    assert "Error:" in out_bad.err
    for secret in (embedded_pw, proxy_secret, core_secret, llm_secret, emb_secret):
        assert secret not in (out_bad.out + out_bad.err)

    # 3b. Embedded userinfo credentials in --memohub-url -> exit 2 without echoing secret
    memohub_pw = "secret-pass"
    rc_bad_mh_url = cli.main(
        [
            "proxy",
            "--memohub-url",
            f"http://svc:{memohub_pw}@127.0.0.1:8765",
            "--check-only",
        ]
    )
    assert rc_bad_mh_url == 2
    out_bad_mh = capsys.readouterr()
    assert "Error:" in out_bad_mh.err
    assert "memohub_url" in out_bad_mh.err
    for secret in (memohub_pw, proxy_secret, core_secret, llm_secret, emb_secret):
        assert secret not in (out_bad_mh.out + out_bad_mh.err)

    # 4. Launch mode invokes uvicorn.run with validated FastAPI app & overrides
    uvicorn_runs: list[tuple[Any, str, int, bool]] = []

    def fake_uvicorn_run(app_obj: Any, *, host: str, port: int, reload: bool = False) -> None:
        uvicorn_runs.append((app_obj, host, port, reload))

    monkeypatch.setattr(cli.uvicorn, "run", fake_uvicorn_run)
    rc_run = cli.main(
        [
            "proxy",
            "--host",
            "127.0.0.1",
            "--port",
            "8779",
            "--recall-timeout-ms",
            "150",
            "--allowed-hosts",
            "api.openai.com,api.anthropic.com",
        ]
    )
    assert rc_run == 0
    assert len(uvicorn_runs) == 1
    proxy_app, run_host, run_port, run_reload = uvicorn_runs[0]
    assert run_host == "127.0.0.1"
    assert run_port == 8779
    assert run_reload is False
    assert proxy_app.state.config.recall_timeout_ms == 150
    launch_out = capsys.readouterr()
    for secret in (proxy_secret, core_secret, llm_secret, emb_secret):
        assert secret not in (launch_out.out + launch_out.err)

    # 5. Console script `memohub-proxy` registered in pyproject.toml and executable in .venv
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'memohub-proxy = "memohub.proxy.app:main"' in pyproject_text
    proxy_exe = "memohub-proxy.exe" if sys.platform == "win32" else "memohub-proxy"
    proxy_script = Path(sys.executable).with_name(proxy_exe)
    assert proxy_script.is_file(), f"Console script not installed at {proxy_script}"
    proc = subprocess.run(
        [str(proxy_script), "--check-only"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={
            **os.environ,
            "PYTHONUTF8": "1",
            "MEMOHUB_PROXY_ALLOWED_UPSTREAM_HOSTS": "api.openai.com,api.anthropic.com",
        },
        check=False,
    )
    assert proc.returncode == 0
    assert "Check passed: proxy configuration valid." in proc.stdout


def test_cli_doctor_reports_redacted_judge_flags_and_keeps_judge_optional(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify doctor --json and human output expose judge booleans without leaking judge key."""
    judge_secret = "sk-judge-cli-ultra-secret-4242"
    _isolate_env(monkeypatch, tmp_path)

    # 1. Judge unset: booleans are False, yet ready_for_mode stays True (optional for memohub up)
    assert cli.main(["doctor", "--json"]) == 0
    unset_report = json.loads(capsys.readouterr().out)
    assert unset_report["judge_api_key_configured"] is False
    assert unset_report["judge_base_url_configured"] is False
    assert unset_report["judge_model_configured"] is False
    assert unset_report["ready_for_mode"] is True
    assert all("JUDGE" not in item for item in unset_report["missing_requirements"])

    # 2. Judge configured: booleans flip True and raw judge_api_key never leaks
    _isolate_env(
        monkeypatch,
        tmp_path,
        judge_key=judge_secret,
        judge_base_url="https://judge.example/v1",
        judge_model="judge-fixed-v1",
    )
    assert cli.main(["doctor", "--json"]) == 0
    json_captured = capsys.readouterr()
    assert judge_secret not in (json_captured.out + json_captured.err)
    set_report = json.loads(json_captured.out)
    assert set_report["judge_api_key_configured"] is True
    assert set_report["judge_base_url_configured"] is True
    assert set_report["judge_model_configured"] is True

    assert cli.main(["doctor"]) == 0
    human_captured = capsys.readouterr()
    assert judge_secret not in (human_captured.out + human_captured.err)
    assert "judge=True" in human_captured.out

    # 3. _sanitize_error_text also redacts judge_api_key
    cfg = Settings()
    sanitized = cli._sanitize_error_text(f"Judge failed using {judge_secret}", cfg)
    assert judge_secret not in sanitized
    assert "[REDACTED]" in sanitized


def test_cli_doctor_reports_redacted_rerank_flags_and_sanitizes_rerank_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify doctor --json/human output expose rerank booleans and never leak rerank key."""
    rerank_secret = "sk-rerank-cli-ultra-secret-5353"
    _isolate_env(monkeypatch, tmp_path)

    # 1. Rerank disabled & unset: booleans are False, ready_for_mode stays True
    assert cli.main(["doctor", "--json"]) == 0
    unset_report = json.loads(capsys.readouterr().out)
    assert unset_report["rerank_enabled"] is False
    assert unset_report["rerank_api_key_configured"] is False
    assert unset_report["rerank_model_configured"] is False
    assert unset_report["rerank_base_url_configured"] is False
    assert unset_report["ready_for_mode"] is True

    # 2. Rerank enabled & configured: all 4 booleans flip True and raw secret never leaks
    _isolate_env(
        monkeypatch,
        tmp_path,
        enable_rerank=True,
        rerank_key=rerank_secret,
        rerank_base_url="https://rerank.example/v1",
        rerank_model="BAAI/bge-reranker-v2-m3",
    )
    assert cli.main(["doctor", "--json"]) == 0
    json_captured = capsys.readouterr()
    assert rerank_secret not in (json_captured.out + json_captured.err)
    set_report = json.loads(json_captured.out)
    assert set_report["rerank_enabled"] is True
    assert set_report["rerank_api_key_configured"] is True
    assert set_report["rerank_model_configured"] is True
    assert set_report["rerank_base_url_configured"] is True

    assert cli.main(["doctor"]) == 0
    human_captured = capsys.readouterr()
    assert rerank_secret not in (human_captured.out + human_captured.err)
    assert "rerank=True (enabled=True)" in human_captured.out

    # 3. _sanitize_error_text also redacts rerank_api_key
    cfg = Settings()
    sanitized = cli._sanitize_error_text(f"Rerank failed using {rerank_secret}", cfg)
    assert rerank_secret not in sanitized
    assert "[REDACTED]" in sanitized

    # 4. _cmd_eval cfg=None fallback path also redacts MEMOHUB_RERANK_API_KEY
    def _fail_settings() -> Settings:
        raise ValueError(f"Settings init failed with {rerank_secret}")

    monkeypatch.setattr(cli, "Settings", _fail_settings)
    rc_eval_err = cli.main(["eval"])
    assert rc_eval_err == 2
    eval_err = capsys.readouterr()
    assert rerank_secret not in (eval_err.out + eval_err.err)
    assert "[REDACTED]" in eval_err.err


def test_cli_eval_judge_requires_live_and_fails_fast_without_primary_llm_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`eval --judge` requires `--live` and fails fast (exit 2) when MEMOHUB_JUDGE_* is missing."""
    import memohub.eval_runner as eval_runner_module

    llm_secret = "sk-primary-llm-secret-111"
    _isolate_env(monkeypatch, tmp_path, llm_key=llm_secret, emb_key="sk-primary-emb-222")
    monkeypatch.setenv("MEMOHUB_LLM_MODEL", "deepseek-chat")
    monkeypatch.setenv("MEMOHUB_LLM_BASE_URL", "https://api.deepseek.com/v1")

    runner_calls: list[Any] = []

    async def _forbid_run_benchmark(*args: Any, **kwargs: Any) -> Any:
        runner_calls.append((args, kwargs))
        raise AssertionError("run_benchmark must not be called when --judge preflight fails")

    monkeypatch.setattr(eval_runner_module, "run_benchmark", _forbid_run_benchmark)

    # Parser defaults & help text
    parser = cli.build_parser()
    ns_default = parser.parse_args(["eval"])
    assert ns_default.judge is False
    ns_judge = parser.parse_args(["eval", "--live", "--judge"])
    assert ns_judge.live is True
    assert ns_judge.judge is True

    # 1. --judge without --live -> exit 2 immediately
    rc_no_live = cli.main(["eval", "--judge"])
    assert rc_no_live == 2
    err_no_live = capsys.readouterr().err
    assert "--judge requires --live" in err_no_live
    assert runner_calls == []

    # 2. --live --judge with only MEMOHUB_LLM_* configured -> exit 2, never calls run_benchmark
    rc_missing_key = cli.main(["eval", "--live", "--judge"])
    assert rc_missing_key == 2
    err_missing_key = capsys.readouterr().err
    assert "MEMOHUB_JUDGE_API_KEY" in err_missing_key
    assert llm_secret not in err_missing_key
    assert runner_calls == []

    # 3. --live --judge with key set but missing MEMOHUB_JUDGE_MODEL -> exit 2, redacts key
    judge_secret = "sk-judge-only-key-333"
    monkeypatch.setenv("MEMOHUB_JUDGE_API_KEY", judge_secret)
    rc_missing_model = cli.main(["eval", "--live", "--judge"])
    assert rc_missing_model == 2
    err_missing_model = capsys.readouterr().err
    assert "MEMOHUB_JUDGE_MODEL" in err_missing_model
    assert judge_secret not in err_missing_model
    assert runner_calls == []


def test_cli_eval_live_judge_invokes_run_benchmark_with_fixed_judge_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Valid MEMOHUB_JUDGE_* invokes run_benchmark(..., live=True, judge=True, judge_client=...)."""
    import memohub.eval_runner as eval_runner_module
    from memohub.eval_judge import FixedJudgeClient

    judge_secret = "sk-judge-valid-secret-888"
    _isolate_env(
        monkeypatch,
        tmp_path,
        judge_key=judge_secret,
        judge_base_url="https://judge.example/v1",
        judge_model="judge-fixed-v1",
    )

    dataset = tmp_path / "dummy_dataset.json"
    dataset.write_text('{"version": "2.0.0", "cases": []}', encoding="utf-8")

    captured_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    gate_flag = {"passed": True}

    async def fake_run_benchmark(*args: Any, **kwargs: Any) -> Any:
        captured_calls.append((args, kwargs))
        return eval_runner_module.EvalSummary(
            dataset_version="2.0.0",
            mode="live" if kwargs.get("live") else "offline",
            total_cases=1,
            passed_cases=1 if gate_flag["passed"] else 0,
            pass_rate=1.0 if gate_flag["passed"] else 0.0,
            category_breakdown={},
            acl_leakage_count=0,
            erasure_residue_count=0,
            profile_p50_ms=1.0,
            profile_p95_ms=2.0,
            recall_p50_ms=5.0,
            recall_p95_ms=10.0,
            gates_passed=gate_flag["passed"],
            results=[],
        )

    monkeypatch.setattr(eval_runner_module, "run_benchmark", fake_run_benchmark)

    # 1. --live --judge passes judge=True and a validated FixedJudgeClient instance
    rc_pass = cli.main(["eval", "--dataset", str(dataset), "--live", "--judge", "--json"])
    assert rc_pass == 0
    out_pass = capsys.readouterr()
    assert judge_secret not in (out_pass.out + out_pass.err)
    assert len(captured_calls) == 1
    args_1, kwargs_1 = captured_calls[0]
    assert args_1 == (dataset,)
    assert kwargs_1["live"] is True
    assert kwargs_1["judge"] is True
    assert isinstance(kwargs_1["judge_client"], FixedJudgeClient)
    assert kwargs_1["judge_client"].model_name == "judge-fixed-v1"

    # 2. Failing gate with --live --judge returns exit code 1
    gate_flag["passed"] = False
    rc_fail = cli.main(["eval", "--dataset", str(dataset), "--live", "--judge", "--json"])
    assert rc_fail == 1
    _ = capsys.readouterr()

    # 3. Without --judge, backward-compatible call signature (no judge/judge_client kwargs)
    captured_calls.clear()
    gate_flag["passed"] = True
    rc_plain = cli.main(["eval", "--dataset", str(dataset), "--json"])
    assert rc_plain == 0
    _ = capsys.readouterr()
    assert len(captured_calls) == 1
    args_plain, kwargs_plain = captured_calls[0]
    assert args_plain == (dataset,)
    assert kwargs_plain == {"live": False}

    # 3b. --live without --judge succeeds when primary keys are set and MEMOHUB_JUDGE_* is unset
    captured_calls.clear()
    with monkeypatch.context() as mp:
        mp.setenv("MEMOHUB_LLM_API_KEY", "primary-llm-key-ok")
        mp.setenv("MEMOHUB_EMBEDDING_API_KEY", "primary-emb-key-ok")
        mp.delenv("MEMOHUB_JUDGE_API_KEY", raising=False)
        mp.delenv("MEMOHUB_JUDGE_BASE_URL", raising=False)
        mp.delenv("MEMOHUB_JUDGE_MODEL", raising=False)
        rc_live_no_judge = cli.main(["eval", "--dataset", str(dataset), "--live", "--json"])
    assert rc_live_no_judge == 0
    _ = capsys.readouterr()
    assert len(captured_calls) == 1
    args_live, kwargs_live = captured_calls[0]
    assert args_live == (dataset,)
    assert kwargs_live == {"live": True}

    # 4. Runtime failure during judge scoring exits 2 with sanitized stderr
    async def failing_run_benchmark(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(f"Judge backend failed with {judge_secret}")

    monkeypatch.setattr(eval_runner_module, "run_benchmark", failing_run_benchmark)
    rc_err = cli.main(["eval", "--dataset", str(dataset), "--live", "--judge"])
    assert rc_err == 2
    err_out = capsys.readouterr().err
    assert judge_secret not in err_out
    assert "[REDACTED]" in err_out


def test_cli_doctor_reports_dream_background_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify doctor --json and human output expose Dream background flags."""
    _isolate_env(monkeypatch, tmp_path)
    monkeypatch.delenv("MEMOHUB_DREAM_INTERVAL_S", raising=False)

    assert cli.main(["doctor", "--json"]) == 0
    default_report = json.loads(capsys.readouterr().out)
    assert default_report["dream_background_enabled"] is False
    assert default_report["dream_interval_s"] == 0.0

    monkeypatch.setenv("MEMOHUB_DREAM_INTERVAL_S", "900")
    assert cli.main(["doctor", "--json"]) == 0
    enabled_report = json.loads(capsys.readouterr().out)
    assert enabled_report["dream_background_enabled"] is True
    assert enabled_report["dream_interval_s"] == 900.0

    assert cli.main(["doctor"]) == 0
    human_out = capsys.readouterr().out
    assert "background_enabled=True" in human_out
    assert "interval_s=900.0" in human_out


def test_cli_doctor_reports_offload_threshold_chars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify doctor --json reports offload_threshold_chars default and env override."""
    _isolate_env(monkeypatch, tmp_path)
    monkeypatch.delenv("MEMOHUB_OFFLOAD_THRESHOLD_CHARS", raising=False)

    assert cli.main(["doctor", "--json"]) == 0
    default_report = json.loads(capsys.readouterr().out)
    assert default_report["offload_threshold_chars"] == 8000

    monkeypatch.setenv("MEMOHUB_OFFLOAD_THRESHOLD_CHARS", "12000")
    assert cli.main(["doctor", "--json"]) == 0
    custom_report = json.loads(capsys.readouterr().out)
    assert custom_report["offload_threshold_chars"] == 12000


def test_cli_dream_pure_http_success_error_redaction_and_proxy_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `memohub dream` thin HTTP client: JSON/human output, secret redaction & NO_PROXY."""
    secret_key = "team-dream-bearer-ultra-secret-9988"
    _isolate_env(monkeypatch, tmp_path, api_key=secret_key)

    captured_requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            (str(request.url), dict(request.headers), json.loads(request.content.decode("utf-8")))
        )
        return httpx.Response(
            200,
            json={
                "space_id": "personal:alice",
                "dry_run": True,
                "buckets_scanned": 1,
                "deduped_facts": 1,
                "decay_updated": 3,
                "observations_created": 0,
                "skipped_buckets": 0,
                "aborted_buckets": 0,
                "buckets": [
                    {
                        "visibility": "private",
                        "owner_scope": "user:alice",
                        "active_l1_count": 3,
                        "deduped_count": 1,
                        "decay_updated_count": 3,
                        "observation_id": None,
                        "status": "dry_run",
                    }
                ],
                "latency_ms": 4.2,
            },
        )

    monkeypatch.setattr(
        cli,
        "_create_http_client",
        lambda _url, *, timeout=60.0: httpx.Client(
            transport=httpx.MockTransport(_ok_handler),
            timeout=timeout,
            trust_env=False,
        ),
    )

    rc_json = cli.main(
        [
            "dream",
            "--space",
            "personal:alice",
            "--base-url",
            "http://127.0.0.1:8765/",
            "--api-key",
            secret_key,
            "--tenant-id",
            "t_dream",
            "--user-id",
            "alice",
            "--agent-id",
            "codex",
            "--roles",
            "owner",
            "--min-facts",
            "2",
            "--visibility",
            "private",
            "--dry-run",
            "--json",
        ]
    )
    assert rc_json == 0
    out_json = capsys.readouterr()
    assert secret_key not in (out_json.out + out_json.err)
    parsed = json.loads(out_json.out)
    assert parsed["space_id"] == "personal:alice"
    assert parsed["dry_run"] is True
    assert parsed["buckets_scanned"] == 1
    assert len(captured_requests) == 1
    req_url, req_headers, req_body = captured_requests[0]
    assert req_url == "http://127.0.0.1:8765/v1/spaces/personal%3Aalice/dream"
    assert req_headers["authorization"] == f"Bearer {secret_key}"
    assert req_headers["x-tenant-id"] == "t_dream"
    assert req_headers["x-user-id"] == "alice"
    assert req_headers["x-agent-id"] == "codex"
    assert req_headers["x-roles"] == "owner"
    assert req_body == {"dry_run": True, "min_facts": 2, "visibility": "private"}

    # Human-readable output path
    rc_human = cli.main(
        [
            "dream",
            "--space",
            "personal:alice",
            "--base-url",
            "http://127.0.0.1:8765",
            "--api-key",
            secret_key,
        ]
    )
    assert rc_human == 0
    human_cap = capsys.readouterr()
    assert "MemoHub Dream Consolidation" in human_cap.out
    assert "private/user:alice" in human_cap.out
    assert secret_key not in (human_cap.out + human_cap.err)

    # HTTP error response containing api_key MUST redact secret
    def _err_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"detail": f"Unauthorized token {secret_key}"},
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
    rc_401 = cli.main(
        [
            "dream",
            "--space",
            "team:eng",
            "--base-url",
            "http://127.0.0.1:8765",
            "--api-key",
            secret_key,
        ]
    )
    assert rc_401 == 1
    err_401 = capsys.readouterr()
    assert "HTTP 401" in err_401.err
    assert secret_key not in (err_401.out + err_401.err)
    assert "[REDACTED]" in err_401.err

    # Transport exception containing api_key MUST redact secret
    def _transport_fail(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Connection refused with key={secret_key}")

    monkeypatch.setattr(
        cli,
        "_create_http_client",
        lambda _url, *, timeout=60.0: httpx.Client(
            transport=httpx.MockTransport(_transport_fail),
            timeout=timeout,
            trust_env=False,
        ),
    )
    rc_conn = cli.main(
        [
            "dream",
            "--space",
            "team:eng",
            "--base-url",
            "http://127.0.0.1:8765",
            "--api-key",
            secret_key,
        ]
    )
    assert rc_conn == 1
    err_conn = capsys.readouterr()
    assert secret_key not in (err_conn.out + err_conn.err)
    assert "[REDACTED]" in err_conn.err

    # Validation errors: blank space or embedded credentials in --base-url -> exit 2, no leak
    rc_blank = cli.main(["dream", "--space", "   "])
    assert rc_blank == 2
    _ = capsys.readouterr()
    rc_cred_url = cli.main(
        [
            "dream",
            "--space",
            "team:eng",
            "--base-url",
            f"http://user:{secret_key}@127.0.0.1:8765",
        ]
    )
    assert rc_cred_url == 2
    err_cred = capsys.readouterr()
    assert secret_key not in (err_cred.out + err_cred.err)

    # Loopback & malformed CIDR NO_PROXY fallback on real _create_http_client
    monkeypatch.undo()
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1,10.0.0.0/8,::1/128")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1,::1,10.0.0.0/8,::1/128")
    with cli._create_http_client("http://127.0.0.1:8765/v1/spaces/x/dream") as c_loop:
        assert c_loop._mounts == {}
    with cli._create_http_client("http://10.1.2.3:8765/v1/spaces/x/dream") as c_cidr:
        assert c_cidr._mounts == {}

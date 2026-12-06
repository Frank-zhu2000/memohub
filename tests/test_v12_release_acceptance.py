"""v1.2.0 M4 Release Gate: version sync (1.2.0), 6-suite CI, showcase PNGs, README & report."""

from __future__ import annotations

import ipaddress
import json
import re
import tomllib
from pathlib import Path
from urllib.parse import urlparse

import yaml

from memohub import __version__
from memohub.api.app import app
from memohub.cli import build_parser, export_openapi_schema

REPO_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_VERSION = "1.2.0"
_ALLOWED_LOCK_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org"})

V12_NON_FIXTURE_DELIVERABLES: tuple[Path, ...] = (
    REPO_ROOT / "pyproject.toml",
    REPO_ROOT / "src" / "memohub" / "__init__.py",
    REPO_ROOT / "charts" / "memohub" / "Chart.yaml",
    REPO_ROOT / "docs" / "openapi.json",
    REPO_ROOT / ".github" / "workflows" / "ci.yml",
    REPO_ROOT / ".env.example",
    REPO_ROOT / "README.md",
    REPO_ROOT / "README_EN.md",
    REPO_ROOT / "INSTALL.md",
    REPO_ROOT / "AGENTS.md",
    REPO_ROOT / "site" / "index.html",
    REPO_ROOT / "site" / "app.js",
    REPO_ROOT / "site" / "styles.css",
    REPO_ROOT / "docs" / "reports" / "v1.2-eval-and-release-report.md",
    REPO_ROOT / "src" / "memohub" / "core" / "multimodal_parsers.py",
    REPO_ROOT / "src" / "memohub" / "core" / "attachment_store.py",
    REPO_ROOT / "src" / "memohub" / "connectors" / "watch.py",
    REPO_ROOT / "src" / "memohub" / "connectors" / "git_ingest.py",
    REPO_ROOT / "src" / "memohub" / "connectors" / "github_sync.py",
    REPO_ROOT / "src" / "memohub" / "connectors" / "feishu_sync.py",
)

V12_ALL_DELIVERABLES: tuple[Path, ...] = (
    *V12_NON_FIXTURE_DELIVERABLES,
    REPO_ROOT / "evals" / "q1_q24_benchmark.json",
)

_WINDOWS_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[/\\]")
_IPV4_CANDIDATE_RE = re.compile(r"(?<![0-9.])(?:\d{1,3}\.){3}\d{1,3}(?![0-9.])")
_PLAINTEXT_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_or_deepseek_key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("github_pat", re.compile(r"\b(?:github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,})\b")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----")),
)
_ENV_PLACEHOLDER_VALUES = frozenset(
    {
        "",
        "sk-your-llm-key",
        "sk-your-embedding-key",
        "change-me-in-team-mode",
        "memohub",
        "minioadmin",
        "minioadmin123",
    }
)


def _load_local_env_secrets() -> list[str]:
    env_path = REPO_ROOT / ".env"
    if not env_path.is_file():
        return []
    secrets: list[str] = []
    secret_keys = {
        "MEMOHUB_API_KEY",
        "MEMOHUB_LLM_API_KEY",
        "MEMOHUB_EMBEDDING_API_KEY",
        "MEMOHUB_JUDGE_API_KEY",
        "MEMOHUB_RERANK_API_KEY",
        "MEMOHUB_DECISION_MODEL_API_KEY",
        "MEMOHUB_VLM_API_KEY",
        "MEMOHUB_MINERU_API_KEY",
        "MEMOHUB_ASR_API_KEY",
        "MEMOHUB_PG_PASSWORD",
        "MEMOHUB_WEBHOOK_SIGNING_SECRET",
        "MEMOHUB_KMS_MASTER_KEY",
        "MEMOHUB_KMS_HTTP_TOKEN",
        "MEMOHUB_ARCHIVE_S3_ACCESS_KEY",
        "MEMOHUB_ARCHIVE_S3_SECRET_KEY",
        "MEMOHUB_ERASURE_CERT_SIGNING_KEY",
        "MEMOHUB_OTEL_HEADERS_JSON",
    }
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        val = value.strip().strip("'\"")
        if (
            key.strip() in secret_keys
            and val
            and val not in _ENV_PLACEHOLDER_VALUES
            and len(val) >= 8
        ):
            secrets.append(val)
    return secrets


def _find_public_ipv4_addresses(content: str) -> list[str]:
    hits: list[str] = []
    for candidate in _IPV4_CANDIDATE_RE.findall(content):
        try:
            addr = ipaddress.IPv4Address(candidate)
        except ValueError:
            continue
        if addr.is_global:
            hits.append(candidate)
    return hits


def _collect_lock_urls(lock_doc: dict) -> list[str]:
    urls: list[str] = []
    for pkg in lock_doc.get("package", []):
        source = pkg.get("source")
        if isinstance(source, dict) and isinstance(source.get("registry"), str):
            urls.append(source["registry"])
        sdist = pkg.get("sdist")
        if isinstance(sdist, dict) and isinstance(sdist.get("url"), str):
            urls.append(sdist["url"])
        for wheel in pkg.get("wheels", []):
            if isinstance(wheel, dict) and isinstance(wheel.get("url"), str):
                urls.append(wheel["url"])
    return urls


def test_v12_version_synchronized_across_all_six_artifacts() -> None:
    """pyproject.toml, __init__.py, uv.lock (canonical PyPI), Chart.yaml, CLI & openapi.json
    are all synchronized at 1.2.0.
    """
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == EXPECTED_VERSION
    assert __version__ == EXPECTED_VERSION

    lock_doc = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    memohub_pkgs = [pkg for pkg in lock_doc.get("package", []) if pkg.get("name") == "memohub"]
    assert len(memohub_pkgs) == 1
    assert memohub_pkgs[0]["version"] == EXPECTED_VERSION

    lock_urls = _collect_lock_urls(lock_doc)
    assert lock_urls
    non_canonical = [
        u for u in lock_urls if (urlparse(u).hostname or "").lower() not in _ALLOWED_LOCK_HOSTS
    ]
    assert not non_canonical, f"Non-canonical mirror URLs in uv.lock: {non_canonical[:5]}"

    chart_doc = yaml.safe_load(
        (REPO_ROOT / "charts" / "memohub" / "Chart.yaml").read_text(encoding="utf-8")
    )
    assert str(chart_doc["version"]) == EXPECTED_VERSION
    assert str(chart_doc["appVersion"]) == EXPECTED_VERSION

    parser = build_parser()
    version_actions = [a for a in parser._actions if "--version" in a.option_strings]
    assert len(version_actions) == 1
    assert getattr(version_actions[0], "version", None) == f"memohub {EXPECTED_VERSION}"

    openapi_path = REPO_ROOT / "docs" / "openapi.json"
    snapshot_text = openapi_path.read_text(encoding="utf-8")
    assert snapshot_text == f"{export_openapi_schema()}\n"
    schema = json.loads(snapshot_text)
    assert schema["info"]["version"] == EXPECTED_VERSION
    assert schema == app.openapi()

    for required_v12_path in (
        "/v1/spaces/{space_id}/attachments",
        "/v1/attachments/{attachment_id}",
        "/v1/attachments/{attachment_id}/content",
        "/v1/attachments/{attachment_id}:reparse",
        "/v1/spaces/{space_id}/connectors",
        "/v1/connectors/{connector_id}",
        "/v1/connectors/{connector_id}/cursors",
        "/v1/connectors/{connector_id}:tombstone",
    ):
        assert required_v12_path in schema["paths"], (
            f"OpenAPI missing v1.2 path {required_v12_path}"
        )


def test_v12_ci_enforces_6_benchmark_suites_and_memorybench() -> None:
    """CI enforces Q1-Q24 (192) default + 160/128/96/64/40 + MemoryBench + PG16 RLS + Docker."""
    ci_doc = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    jobs = ci_doc.get("jobs", {})
    assert list(jobs.keys()) == ["lint-unit-eval", "postgres-rls-contract", "docker-team-image"]
    lint_job = jobs["lint-unit-eval"]
    assert "Q1-Q24" in lint_job["name"]
    joined = "\n".join(str(step.get("run", "")) for step in lint_job.get("steps", []))
    for cmd in (
        "uv run memohub eval --json",
        "uv run memohub eval --dataset evals/q1_q20_benchmark.json --json",
        "uv run memohub eval --dataset evals/q1_q16_benchmark.json --json",
        "uv run memohub eval --dataset evals/q1_q12_benchmark.json --json",
        "uv run memohub eval --dataset evals/q1_q8_benchmark.json --json",
        "uv run memohub eval --dataset evals/q1_q5_benchmark.json --json",
        "uv run memohub eval-memorybench --benchmark longmemeval --json",
        "uv run memohub eval-memorybench --benchmark locomo --json",
    ):
        assert cmd in joined, f"CI missing gate command: {cmd}"


def test_v12_showcase_assets_readme_and_release_report_verified_evidence() -> None:
    """README, README_EN, site/, live Panel 7-8 PNGs, and v1.2 report align on v1.2.0 evidence."""
    readme_zh = (REPO_ROOT / "README.md").read_text("utf-8")
    readme_en = (REPO_ROOT / "README_EN.md").read_text("utf-8")
    site_html = (REPO_ROOT / "site" / "index.html").read_text("utf-8")
    report = (REPO_ROOT / "docs" / "reports" / "v1.2-eval-and-release-report.md").read_text("utf-8")

    for png_name in (
        "console-attachments-light.png",
        "console-attachments-dark.png",
        "console-connectors-light.png",
        "console-connectors-dark.png",
    ):
        png_path = REPO_ROOT / "site" / "assets" / "console" / png_name
        assert png_path.is_file(), f"Missing captured console PNG: {png_path}"
        assert png_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    for required in (
        EXPECTED_VERSION,
        "Q1–Q24",
        "192",
        "evals/q1_q24_benchmark.json",
        "docs/reports/v1.2-eval-and-release-report.md",
        "25",
        "15",
        "console-attachments-light.png",
        "console-connectors-light.png",
    ):
        assert required in readme_zh, f"README.md missing v1.2 reference: {required!r}"
        assert required in readme_en, f"README_EN.md missing v1.2 reference: {required!r}"

    assert EXPECTED_VERSION in site_html
    assert "192 / 192" in site_html

    for required_rep in (
        EXPECTED_VERSION,
        "PR #38",
        "PR #39",
        "PR #40",
        "PR #41",
        "PR #42",
        "PR #43",
        "192 / 192",
        "160 / 160",
        "128 / 128",
        "96 / 96",
        "64 / 64",
        "40 / 40",
        "Q21_multimodal_attachments_and_encryption",
        "Q22_sync_ledger_watch_git_and_tombstone",
        "Q23_cloudevents_and_github_feishu_sync",
        "Q24_console_v12_and_mcp_15_tools",
        "011_v12_attachments.sql",
        "012_v12_connectors_and_cursors.sql",
        "25",
        "102",
        "FORCE RLS",
        "qwen3-vl-plus",
        "step-asr",
        "0.7692",
        "0.4274",
        "CLOUD_V120_FULL_STACK_PG16_25RLS_OK",
        "CLOUD_V120_DOCKER_TEAM_BOOT_OK",
    ):
        assert required_rep in report, f"v1.2 report missing evidence: {required_rep!r}"


def test_v12_deliverables_utf8_hygiene_zero_secrets_zero_public_ips_zero_drive_paths() -> None:
    """All v1.2 deliverables are valid UTF-8 with zero drive paths, secrets, or public IPv4s."""
    local_secrets = _load_local_env_secrets()

    for path in V12_ALL_DELIVERABLES:
        assert path.is_file(), f"Missing v1.2 deliverable: {path}"
        content = path.read_text(encoding="utf-8")
        assert content.strip(), f"Empty v1.2 deliverable: {path}"
        drive_hits = _WINDOWS_DRIVE_PATH_RE.findall(content)
        assert not drive_hits, f"Hardcoded Windows drive path in {path}: {drive_hits}"
        for secret in local_secrets:
            assert secret not in content, f"Local .env secret leaked into {path}"

    for path in V12_NON_FIXTURE_DELIVERABLES:
        content = path.read_text(encoding="utf-8")
        for label, pattern in _PLAINTEXT_SECRET_PATTERNS:
            assert not pattern.search(content), f"Plaintext secret ({label}) in {path}"
        public_ips = _find_public_ipv4_addresses(content)
        assert not public_ips, f"Real public IPv4 address leaked into {path}: {public_ips}"

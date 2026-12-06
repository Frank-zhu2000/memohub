"""v1.0.0 M4 Release Gate: version sync, uv.lock PyPI hygiene, Helm, OpenAPI, CI 128/96/64/40."""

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
MIN_V10_VERSION = (1, 0, 0)
HISTORICAL_V10_VERSION = "1.0.0"


def _parse_semver(version_str: str) -> tuple[int, int, int]:
    parts = version_str.split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts), (
        f"Expected X.Y.Z semver, got {version_str!r}"
    )
    return (int(parts[0]), int(parts[1]), int(parts[2]))

_ALLOWED_LOCK_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org"})

V10_NON_FIXTURE_DELIVERABLES: tuple[Path, ...] = (
    REPO_ROOT / "pyproject.toml",
    REPO_ROOT / "src" / "memohub" / "__init__.py",
    REPO_ROOT / "charts" / "memohub" / "Chart.yaml",
    REPO_ROOT / "charts" / "memohub" / "values.yaml",
    REPO_ROOT / "docs" / "openapi.json",
    REPO_ROOT / ".github" / "workflows" / "ci.yml",
    REPO_ROOT / ".env.example",
    REPO_ROOT / "docker-compose.yml",
    REPO_ROOT / "README.md",
    REPO_ROOT / "docs" / "reports" / "v1.0-eval-and-release-report.md",
    REPO_ROOT / "src" / "memohub" / "console" / "router.py",
    REPO_ROOT / "src" / "memohub" / "console" / "static" / "index.html",
    REPO_ROOT / "src" / "memohub" / "console" / "static" / "console.css",
    REPO_ROOT / "src" / "memohub" / "console" / "static" / "console.js",
)

V10_ALL_DELIVERABLES: tuple[Path, ...] = (
    *V10_NON_FIXTURE_DELIVERABLES,
    REPO_ROOT / "evals" / "q1_q16_benchmark.json",
    REPO_ROOT / "evals" / "q1_q12_benchmark.json",
    REPO_ROOT / "evals" / "q1_q8_benchmark.json",
    REPO_ROOT / "evals" / "q1_q5_benchmark.json",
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
        "MEMOHUB_PG_PASSWORD",
        "MEMOHUB_WEBHOOK_SIGNING_SECRET",
        "MEMOHUB_KMS_MASTER_KEY",
        "MEMOHUB_KMS_HTTP_TOKEN",
        "MEMOHUB_ARCHIVE_S3_ACCESS_KEY",
        "MEMOHUB_ARCHIVE_S3_SECRET_KEY",
        "MEMOHUB_ERASURE_CERT_SIGNING_KEY",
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


def _count_openapi_metrics(schema: dict) -> tuple[int, int, int]:
    paths = schema.get("paths", {})
    op_count = sum(
        len([m for m in path_item if m.lower() in {"get", "post", "put", "patch", "delete"}])
        for path_item in paths.values()
        if isinstance(path_item, dict)
    )
    tag_count = len(schema.get("tags", []))
    return len(paths), op_count, tag_count


def test_v10_version_synchronized_across_pyproject_init_lock_chart_cli_and_openapi() -> None:
    """pyproject.toml, __init__.py, uv.lock (canonical PyPI), Chart.yaml, CLI & openapi.json
    are all synchronized at >= 1.0.0.
    """
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    current_version = str(pyproject["project"]["version"])
    assert _parse_semver(current_version) >= MIN_V10_VERSION
    assert __version__ == current_version

    lock_doc = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    memohub_pkgs = [pkg for pkg in lock_doc.get("package", []) if pkg.get("name") == "memohub"]
    assert len(memohub_pkgs) == 1
    assert memohub_pkgs[0]["version"] == current_version

    lock_urls = _collect_lock_urls(lock_doc)
    assert lock_urls, "uv.lock must contain package distribution URLs"
    non_canonical_urls = [
        url
        for url in lock_urls
        if (urlparse(url).hostname or "").lower() not in _ALLOWED_LOCK_HOSTS
    ]
    assert not non_canonical_urls, (
        f"uv.lock contains non-canonical mirror URLs: {non_canonical_urls[:5]}"
    )

    chart_doc = yaml.safe_load(
        (REPO_ROOT / "charts" / "memohub" / "Chart.yaml").read_text(encoding="utf-8")
    )
    assert chart_doc["apiVersion"] == "v2"
    assert str(chart_doc["version"]) == current_version
    assert str(chart_doc["appVersion"]) == current_version
    assert not chart_doc.get("dependencies")

    parser = build_parser()
    version_actions = [a for a in parser._actions if "--version" in a.option_strings]
    assert len(version_actions) == 1
    assert getattr(version_actions[0], "version", None) == f"memohub {current_version}"

    openapi_path = REPO_ROOT / "docs" / "openapi.json"
    snapshot_text = openapi_path.read_text(encoding="utf-8")
    assert snapshot_text == f"{export_openapi_schema()}\n"
    schema = json.loads(snapshot_text)
    assert schema["openapi"].startswith("3.1")
    assert schema["info"]["version"] == current_version
    assert schema == app.openapi()

    paths = schema["paths"]
    assert not any(path.startswith("/console") for path in paths)
    for required_v10_path in (
        "/metrics",
        "/v1/spaces/{space_id}/archive",
        "/v1/subjects/{subject_id}/erasure",
        "/v1/erasure-requests",
        "/v1/erasure-requests/{request_id}",
        "/v1/erasure-requests/{request_id}:verify",
        "/v1/tenants/{tenant_id}/quotas",
        "/v1/tenants/{tenant_id}/usage",
    ):
        assert required_v10_path in paths, f"OpenAPI missing v1.0 path: {required_v10_path}"


def test_v10_ci_workflow_enforces_128_96_64_40_eval_helm_and_3_jobs() -> None:
    """GitHub Actions CI preserves 3 jobs and enforces Helm + 128/96/64/40 eval gates."""
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    doc = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    jobs = doc.get("jobs", {})
    assert list(jobs.keys()) == [
        "lint-unit-eval",
        "postgres-rls-contract",
        "docker-team-image",
    ]

    lint_job = jobs["lint-unit-eval"]
    assert (
        "Q1-Q16" in lint_job["name"]
        or "Q1-Q20" in lint_job["name"]
        or "Q1-Q24" in lint_job["name"]
    )
    assert "Helm" in lint_job["name"]

    run_commands = [str(step.get("run", "")) for step in lint_job.get("steps", [])]
    joined = "\n".join(run_commands)
    assert "uv sync --frozen --extra personal --extra team --extra dev" in joined
    assert (
        "uv run ruff check src tests plugins/claude-code/scripts "
        "plugins/cursor/scripts plugins/codex/scripts"
    ) in joined
    assert "uv run pytest -v -W error" in joined
    assert "helm lint --strict charts/memohub" in joined
    assert "helm template mh-default charts/memohub" in joined
    assert "helm template mh-ext charts/memohub" in joined
    assert "helm template mh-full charts/memohub" in joined

    assert any(cmd.strip() == "uv run memohub eval --json" for cmd in run_commands)
    assert any(
        "uv run memohub eval --dataset evals/q1_q12_benchmark.json --json" in cmd
        for cmd in run_commands
    )
    assert any(
        "uv run memohub eval --dataset evals/q1_q8_benchmark.json --json" in cmd
        for cmd in run_commands
    )
    assert any(
        "uv run memohub eval --dataset evals/q1_q5_benchmark.json --json" in cmd
        for cmd in run_commands
    )


def test_v10_readme_documents_m1_through_m4_and_exact_live_openapi_counts() -> None:
    """README.md documents v1.0.0 M1-M4 capabilities and exact live OpenAPI path/op/tag counts."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    path_count, op_count, tag_count = _count_openapi_metrics(app.openapi())
    expected_openapi_counts = f"{path_count} 路径 / {op_count} 操作 / {tag_count} 标签"

    for required in (
        HISTORICAL_V10_VERSION,
        expected_openapi_counts,
        # M1: Redis + KMS + S3/MinIO cold archive + enterprise Compose profile
        "MEMOHUB_ENABLE_REDIS",
        "KmsProvider",
        "LocalMasterKeyProvider",
        "MEMOHUB_ENABLE_ARCHIVE",
        "AES-256-GCM",
        "/v1/spaces/{space_id}/archive",
        "memohub archive",
        "enterprise",
        # M2: RTBF + Crypto-Shredding + DeletionCertificate + 11th MCP tool
        "/v1/subjects/{subject_id}/erasure",
        "dry_run",
        "Crypto-Shredding",
        "DeletionCertificate",
        "HMAC-SHA256",
        "/v1/erasure-requests",
        ":verify",
        "memory_erasure_certificate",
        # M3: 4D Quotas + 5-op Cost Ledger + /metrics + Helm Chart + 16 RLS tables + 63 repo methods
        "429",
        "Retry-After",
        "/v1/tenants/{tenant_id}/quotas",
        "/v1/tenants/{tenant_id}/usage",
        "usage_ledger",
        "/metrics",
        "charts/memohub/",
        "16 张",
        "63",
        # M4: /console 4th thin shell + 128-case Q1-Q16 benchmark + report reference
        "/console",
        "?embed=1",
        "evals/q1_q16_benchmark.json",
        "Q1–Q16",
        "128",
        "docs/reports/v1.0-eval-and-release-report.md",
    ):
        assert required in readme, f"README.md missing required v1.0.0 reference: {required!r}"

    for invalid_policy in ("slots_only", "team_shared"):
        assert invalid_policy not in readme, (
            f"README.md contains invalid ReviewPolicy enum value: {invalid_policy!r}"
        )


def test_v10_deliverables_utf8_hygiene_zero_secrets_zero_public_ips_zero_drive_paths() -> None:
    """All v1.0 deliverables are valid UTF-8 with zero drive paths, secrets, or public IPv4s."""
    local_secrets = _load_local_env_secrets()

    for path in V10_ALL_DELIVERABLES:
        assert path.is_file(), f"Missing v1.0 deliverable: {path}"
        content = path.read_text(encoding="utf-8")
        assert content.strip(), f"Empty v1.0 deliverable: {path}"

        drive_hits = _WINDOWS_DRIVE_PATH_RE.findall(content)
        assert not drive_hits, f"Hardcoded Windows drive path found in {path}: {drive_hits}"

        for secret in local_secrets:
            has_secret = secret in content
            assert not has_secret, f"Local .env secret leaked into {path}"

    for path in V10_NON_FIXTURE_DELIVERABLES:
        content = path.read_text(encoding="utf-8")
        for label, pattern in _PLAINTEXT_SECRET_PATTERNS:
            assert not pattern.search(content), f"Plaintext secret ({label}) found in {path}"

        public_ips = _find_public_ipv4_addresses(content)
        assert not public_ips, f"Real public IPv4 address leaked into {path}: {public_ips}"


def test_v10_eval_and_release_report_has_complete_verified_evidence() -> None:
    """v1.0.0 report cites PRs #19-#25, 128/96/64/40 evals, 16 PG FORCE RLS tables & cloud E2E."""
    report_path = REPO_ROOT / "docs" / "reports" / "v1.0-eval-and-release-report.md"
    assert report_path.is_file(), f"Missing {report_path}"
    report = report_path.read_text(encoding="utf-8")

    for required in (
        "1.0.0",
        "50d76dd",
        "PR #19",
        "150ef05",
        "PR #20",
        "cd1e471",
        "PR #21",
        "4555afc",
        "PR #22",
        "910f3cf",
        "PR #23",
        "4e1ec48",
        "PR #24",
        "e12611b",
        "PR #25",
        "128 / 128",
        "96 / 96",
        "64 / 64",
        "40 / 40",
        "0.267",
        "0.489",
        "2.593",
        "3.493",
        "evals/q1_q16_benchmark.json",
        "Q13_cold_archive_rehydration",
        "Q14_rtbf_crypto_erasure_cert",
        "Q15_quotas_and_cost_ledger",
        "Q16_distributed_cache_and_lock",
        "005_v10_enterprise_tiering.sql",
        "006_v10_erasure_requests.sql",
        "007_v10_quotas_and_ledger.sql",
        "subject_keys",
        "cold_archive_blobs",
        "erasure_requests",
        "tenant_quotas",
        "usage_ledger",
        "FORCE RLS",
        "42 路径 / 51 操作 / 13 标签",
        "charts/memohub/Chart.yaml",
        "memohub-cloud",
        "CLOUD_V100_FULL_STACK_PG16_REDIS7_MINIO_CONSOLE_OK",
        "CLOUD_V100_DOCKER_TEAM_BOOT_AND_CONSOLE_OK",
        "/console",
        "?embed=1",
    ):
        assert required in report, f"v1.0.0 report missing verified evidence: {required!r}"
    for invalid_policy in ("slots_only", "team_shared"):
        assert invalid_policy not in report, (
            f"v1.0.0 report contains invalid ReviewPolicy enum value: {invalid_policy!r}"
        )

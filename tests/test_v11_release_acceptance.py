"""v1.1.0 M4 Release Gate: version sync (1.1.0), PyPI OIDC workflow, 5-suite CI, README & report."""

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
MIN_V11_VERSION = (1, 1, 0)
HISTORICAL_V11_VERSION = "1.1.0"
_ALLOWED_LOCK_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org"})


def _parse_semver(version_str: str) -> tuple[int, int, int]:
    parts = version_str.split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts), (
        f"Expected X.Y.Z semver, got {version_str!r}"
    )
    return (int(parts[0]), int(parts[1]), int(parts[2]))

V11_NON_FIXTURE_DELIVERABLES: tuple[Path, ...] = (
    REPO_ROOT / "pyproject.toml",
    REPO_ROOT / "src" / "memohub" / "__init__.py",
    REPO_ROOT / "charts" / "memohub" / "Chart.yaml",
    REPO_ROOT / "docs" / "openapi.json",
    REPO_ROOT / ".github" / "workflows" / "ci.yml",
    REPO_ROOT / ".github" / "workflows" / "publish-pypi.yml",
    REPO_ROOT / "README.md",
    REPO_ROOT / "README_EN.md",
    REPO_ROOT / "AGENTS.md",
    REPO_ROOT / "docs" / "reports" / "v1.1-eval-and-release-report.md",
    REPO_ROOT / "src" / "memohub" / "eval_memorybench.py",
    REPO_ROOT / "src" / "memohub" / "eval_diagnoser.py",
)

V11_ALL_DELIVERABLES: tuple[Path, ...] = (
    *V11_NON_FIXTURE_DELIVERABLES,
    REPO_ROOT / "evals" / "q1_q20_benchmark.json",
    REPO_ROOT / "evals" / "memorybench_longmemeval_sample.json",
    REPO_ROOT / "evals" / "memorybench_locomo_sample.json",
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


def test_v11_version_synchronized_across_all_six_artifacts() -> None:
    """pyproject.toml, __init__.py, uv.lock (canonical PyPI), Chart.yaml, CLI & openapi.json
    are all synchronized at >= 1.1.0.
    """
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    current_version = str(pyproject["project"]["version"])
    assert _parse_semver(current_version) >= MIN_V11_VERSION
    assert __version__ == current_version

    lock_doc = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    memohub_pkgs = [pkg for pkg in lock_doc.get("package", []) if pkg.get("name") == "memohub"]
    assert len(memohub_pkgs) == 1
    assert memohub_pkgs[0]["version"] == current_version

    lock_urls = _collect_lock_urls(lock_doc)
    assert lock_urls
    non_canonical = [
        u for u in lock_urls if (urlparse(u).hostname or "").lower() not in _ALLOWED_LOCK_HOSTS
    ]
    assert not non_canonical, f"Non-canonical mirror URLs in uv.lock: {non_canonical[:5]}"

    chart_doc = yaml.safe_load(
        (REPO_ROOT / "charts" / "memohub" / "Chart.yaml").read_text(encoding="utf-8")
    )
    assert str(chart_doc["version"]) == current_version
    assert str(chart_doc["appVersion"]) == current_version

    parser = build_parser()
    version_actions = [a for a in parser._actions if "--version" in a.option_strings]
    assert len(version_actions) == 1
    assert getattr(version_actions[0], "version", None) == f"memohub {current_version}"

    openapi_path = REPO_ROOT / "docs" / "openapi.json"
    snapshot_text = openapi_path.read_text(encoding="utf-8")
    assert snapshot_text == f"{export_openapi_schema()}\n"
    schema = json.loads(snapshot_text)
    assert schema["info"]["version"] == current_version
    assert schema == app.openapi()

    for required_v11_path in (
        "/v1/uri/grep",
        "/v1/spaces/{space_id}/resources",
        "/v1/spaces/{space_id}/tags",
        "/v1/spaces/{space_id}/mental-models",
        "/v1/spaces/{space_id}/compact-context",
        "/v1/spaces/{space_id}/keys",
        "/v1/spaces/{space_id}/re-extract",
        "/v1/memories/{memory_id}:rollback",
    ):
        assert required_v11_path in schema["paths"], (
            f"OpenAPI missing v1.1 path {required_v11_path}"
        )


def test_v11_ci_and_pypi_workflows_enforced() -> None:
    """CI gates 160/128/96/64/40 + MemoryBench, and publish-pypi.yml uses OIDC Trusted Publisher."""
    ci_doc = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    jobs = ci_doc.get("jobs", {})
    assert list(jobs.keys()) == ["lint-unit-eval", "postgres-rls-contract", "docker-team-image"]
    lint_job = jobs["lint-unit-eval"]
    assert "Q1-Q20" in lint_job["name"] or "Q1-Q24" in lint_job["name"]
    joined = "\n".join(str(step.get("run", "")) for step in lint_job.get("steps", []))
    for cmd in (
        "uv run memohub eval --json",
        "uv run memohub eval --dataset evals/q1_q16_benchmark.json --json",
        "uv run memohub eval --dataset evals/q1_q12_benchmark.json --json",
        "uv run memohub eval --dataset evals/q1_q8_benchmark.json --json",
        "uv run memohub eval --dataset evals/q1_q5_benchmark.json --json",
        "uv run memohub eval-memorybench --benchmark longmemeval --json",
        "uv run memohub eval-memorybench --benchmark locomo --json",
    ):
        assert cmd in joined, f"CI missing gate command: {cmd}"

    pypi_path = REPO_ROOT / ".github" / "workflows" / "publish-pypi.yml"
    assert pypi_path.is_file()
    pypi_doc = yaml.safe_load(pypi_path.read_text("utf-8"))
    on_block = pypi_doc.get("on") or pypi_doc.get(True) or {}
    assert "workflow_dispatch" in on_block
    assert "v*" in (on_block.get("push", {}).get("tags") or [])
    pub_job = pypi_doc["jobs"]["publish-pypi"]
    assert pub_job["permissions"].get("id-token") == "write"
    pub_steps_text = yaml.safe_dump(pub_job["steps"])
    assert "pypa/gh-action-pypi-publish@release/v1" in pub_steps_text
    build_steps_text = yaml.safe_dump(pypi_doc["jobs"]["build-distributions"]["steps"])
    assert "uv build" in build_steps_text


def test_v11_readme_and_release_report_verified_evidence() -> None:
    """README.md, README_EN.md, and v1.1 release report contain synchronized v1.1.0 evidence."""
    readme_zh = (REPO_ROOT / "README.md").read_text("utf-8")
    readme_en = (REPO_ROOT / "README_EN.md").read_text("utf-8")
    report = (REPO_ROOT / "docs" / "reports" / "v1.1-eval-and-release-report.md").read_text("utf-8")

    for required in (
        HISTORICAL_V11_VERSION,
        "Q1–Q20",
        "160",
        "evals/q1_q20_benchmark.json",
        "eval-memorybench",
        "--diagnose",
        "docs/reports/v1.1-eval-and-release-report.md",
        "22",
    ):
        assert required in readme_zh, f"README.md missing v1.1 reference: {required!r}"
    for required_en in (
        HISTORICAL_V11_VERSION,
        "Q1–Q20",
        "160",
        "eval-memorybench",
        "--diagnose",
        "docs/reports/v1.1-eval-and-release-report.md",
    ):
        assert required_en in readme_en, f"README_EN.md missing v1.1 reference: {required_en!r}"

    for required_rep in (
        HISTORICAL_V11_VERSION,
        "PR #30",
        "PR #31",
        "PR #32",
        "PR #33",
        "PR #34",
        "PR #35",
        "160 / 160",
        "128 / 128",
        "96 / 96",
        "64 / 64",
        "40 / 40",
        "LongMemEval-S",
        "LoCoMo",
        "Q17_rag_resources_and_grep",
        "Q18_evolution_and_mental_models",
        "Q19_compaction_and_scoped_keys",
        "Q20_governance_ops_s3_cert_otel",
        "008_v11_resources_and_tags.sql",
        "009_v11_evolution_and_mental_models.sql",
        "010_v11_scoped_keys.sql",
        "22",
        "86",
        "FORCE RLS",
        "CLOUD_V110_FULL_STACK_PG16_22RLS_OK",
        "CLOUD_V110_DOCKER_TEAM_BOOT_OK",
        ".github/workflows/publish-pypi.yml",
    ):
        assert required_rep in report, f"v1.1 report missing evidence: {required_rep!r}"


def test_v11_deliverables_utf8_hygiene_zero_secrets_zero_public_ips_zero_drive_paths() -> None:
    """All v1.1 deliverables are valid UTF-8 with zero drive paths, secrets, or public IPv4s."""
    local_secrets = _load_local_env_secrets()

    for path in V11_ALL_DELIVERABLES:
        assert path.is_file(), f"Missing v1.1 deliverable: {path}"
        content = path.read_text(encoding="utf-8")
        assert content.strip(), f"Empty v1.1 deliverable: {path}"
        drive_hits = _WINDOWS_DRIVE_PATH_RE.findall(content)
        assert not drive_hits, f"Hardcoded Windows drive path in {path}: {drive_hits}"
        for secret in local_secrets:
            assert secret not in content, f"Local .env secret leaked into {path}"

    for path in V11_NON_FIXTURE_DELIVERABLES:
        content = path.read_text(encoding="utf-8")
        for label, pattern in _PLAINTEXT_SECRET_PATTERNS:
            assert not pattern.search(content), f"Plaintext secret ({label}) in {path}"
        public_ips = _find_public_ipv4_addresses(content)
        assert not public_ips, f"Real public IPv4 address leaked into {path}: {public_ips}"

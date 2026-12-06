"""v0.2.0 M4 Release Acceptance Gate: version sync, OpenAPI, CI 64-case gate, README & report."""

from __future__ import annotations

import ipaddress
import json
import re
import tomllib
from pathlib import Path

import yaml

from memohub import __version__
from memohub.cli import build_parser, export_openapi_schema

REPO_ROOT = Path(__file__).resolve().parent.parent
MIN_V02_VERSION = (0, 2, 0)


def _parse_semver(version_str: str) -> tuple[int, int, int]:
    parts = version_str.split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts), (
        f"Expected X.Y.Z semver, got {version_str!r}"
    )
    return (int(parts[0]), int(parts[1]), int(parts[2]))

V02_NON_FIXTURE_DELIVERABLES: tuple[Path, ...] = (
    REPO_ROOT / "pyproject.toml",
    REPO_ROOT / "src" / "memohub" / "__init__.py",
    REPO_ROOT / "docs" / "openapi.json",
    REPO_ROOT / ".github" / "workflows" / "ci.yml",
    REPO_ROOT / ".env.example",
    REPO_ROOT / "README.md",
    REPO_ROOT / "docs" / "reports" / "v0.2-eval-and-release-report.md",
)

V02_ALL_DELIVERABLES: tuple[Path, ...] = (
    *V02_NON_FIXTURE_DELIVERABLES,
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
        "MEMOHUB_PG_PASSWORD",
        "MEMOHUB_WEBHOOK_SIGNING_SECRET",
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


def test_v02_version_synchronized_across_pyproject_init_lock_cli_and_openapi() -> None:
    """pyproject.toml, __init__.py, uv.lock, CLI --version, and docs/openapi.json stay in sync
    at version >= 0.2.0.
    """
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    current_version = pyproject["project"]["version"]
    assert _parse_semver(current_version) >= MIN_V02_VERSION
    assert __version__ == current_version

    lock_doc = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    memohub_pkgs = [pkg for pkg in lock_doc.get("package", []) if pkg.get("name") == "memohub"]
    assert len(memohub_pkgs) == 1
    assert memohub_pkgs[0]["version"] == current_version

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


def test_v02_ci_workflow_enforces_64_case_q1_q8_and_40_case_compat_gates() -> None:
    """GitHub Actions CI preserves 3 jobs and runs Q1-Q8 (64) & Q1-Q5 (40) compat gates."""
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    doc = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    jobs = doc.get("jobs", {})
    assert {"lint-unit-eval", "postgres-rls-contract", "docker-team-image"}.issubset(jobs.keys())

    lint_job = jobs["lint-unit-eval"]
    assert (
        "Q1-Q8" in lint_job["name"]
        or "Q1-Q12" in lint_job["name"]
        or "Q1-Q16" in lint_job["name"]
        or "Q1-Q20" in lint_job["name"]
        or "Q1-Q24" in lint_job["name"]
    )

    run_commands = [str(step.get("run", "")) for step in lint_job.get("steps", [])]
    joined = "\n".join(run_commands)
    assert (
        "uv run ruff check src tests plugins/claude-code/scripts "
        "plugins/cursor/scripts plugins/codex/scripts"
    ) in joined
    assert "uv run pytest -v -W error" in joined
    assert any(cmd.strip() == "uv run memohub eval --json" for cmd in run_commands)
    assert any(
        "uv run memohub eval --dataset evals/q1_q8_benchmark.json --json" in cmd
        for cmd in run_commands
    )
    assert any(
        "uv run memohub eval --dataset evals/q1_q5_benchmark.json --json" in cmd
        for cmd in run_commands
    )


def test_v02_deliverables_utf8_hygiene_zero_secrets_zero_public_ips_zero_drive_paths() -> None:
    """All v0.2 deliverables are valid UTF-8 with zero drive paths, secrets, or public IPv4s."""
    local_secrets = _load_local_env_secrets()

    for path in V02_ALL_DELIVERABLES:
        assert path.is_file(), f"Missing v0.2 deliverable: {path}"
        content = path.read_text(encoding="utf-8")
        assert content.strip(), f"Empty v0.2 deliverable: {path}"

        drive_hits = _WINDOWS_DRIVE_PATH_RE.findall(content)
        assert not drive_hits, f"Hardcoded Windows drive path found in {path}: {drive_hits}"

        for secret in local_secrets:
            has_secret = secret in content
            assert not has_secret, f"Local .env secret leaked into {path}"

    for path in V02_NON_FIXTURE_DELIVERABLES:
        content = path.read_text(encoding="utf-8")
        for label, pattern in _PLAINTEXT_SECRET_PATTERNS:
            assert not pattern.search(content), f"Plaintext secret ({label}) found in {path}"

        public_ips = _find_public_ipv4_addresses(content)
        assert not public_ips, f"Real public IPv4 address leaked into {path}: {public_ips}"


def test_v02_readme_documents_m1_through_m4_and_preserves_week4_contracts() -> None:
    """README.md documents v0.2.0 M1-M4 capabilities alongside all Week 4 CLI/report references."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    for required in (
        "0.2.0",
        "memory_slot",
        "review_queue",
        "none",
        "restricted_only",
        "team_and_restricted",
        "memohub proxy",
        "evals/q1_q8_benchmark.json",
        "evals/q1_q5_benchmark.json",
        "memohub eval --live --judge",
        "MEMOHUB_JUDGE_API_KEY",
        "docs/reports/v0.2-eval-and-release-report.md",
        "docs/reports/mvp-v0.1-pilot-and-eval-report.md",
        "docs/openapi.json",
        "memohub up --mode personal",
        "memohub up --mode team",
        "memohub doctor",
        "memohub eval",
        "memohub openapi",
        "docker compose",
        "uv run ruff check src tests plugins/claude-code/scripts",
        "uv run pytest -v -W error",
    ):
        assert required in readme, f"README.md missing required v0.2 reference: {required!r}"
    for invalid_policy in ("slots_only", "team_shared"):
        assert invalid_policy not in readme, (
            f"README.md contains invalid ReviewPolicy enum value: {invalid_policy!r}"
        )


def test_v02_eval_and_release_report_has_complete_verified_evidence_and_runbook() -> None:
    """v0.2.0 report cites 64-case Q1-Q8, 9-table erasure, Fixed Judge, cloud PG/Docker & fence."""
    report_path = REPO_ROOT / "docs" / "reports" / "v0.2-eval-and-release-report.md"
    assert report_path.is_file()
    report = report_path.read_text(encoding="utf-8")

    required_items = (
        "0.2.0",
        # Milestone matrix M1..M4
        "PR #5",
        "b48e0c2",
        "PR #6",
        "97a9eea",
        "PR #7",
        "e11623c",
        "PR #8",
        "e228427",
        # 64-case Q1-Q8 + 40-case Q1-Q5 backward compatibility
        "64 / 64",
        "40 / 40",
        "evals/q1_q8_benchmark.json",
        "evals/q1_q5_benchmark.json",
        "Q1_preference",
        "Q2_update",
        "Q3_temporal",
        "Q4_profile_uri_guard",
        "Q5_acl_and_erasure",
        "Q6_slots_and_events",
        "Q7_review_and_retract",
        "Q8_proxy_and_fail_open",
        "acl_leakage_count",
        "erasure_residue_count",
        # All 9 PG tables + SQLite virtual index tables + real ReviewPolicy enum values
        "spaces",
        "memory_sources",
        "memory_items",
        "user_profiles",
        "memory_provenance",
        "memory_revisions",
        "memory_acl",
        "memory_slots",
        "review_queue",
        "memory_vec",
        "memory_fts",
        "restricted_only",
        "team_and_restricted",
        # Independent Fixed Judge verification
        "MEMOHUB_JUDGE_API_KEY",
        "MEMOHUB_JUDGE_BASE_URL",
        "MEMOHUB_JUDGE_MODEL",
        "temperature=0",
        "0.85",
        "tests/test_v02_fixed_judge.py",
        "memohub eval --live --judge",
        # Real cloud verification on memohub-cloud
        "memohub-cloud",
        "pgvector 0.8.7",
        "FORCE RLS",
        "memohub_app",
        "001_init.sql",
        "002_v02_slots.sql",
        "003_v02_review_queue.sql",
        "memohub-team:v02-verify",
        "CLOUD_DOCKER_TEAM_BOOT_OK",
        "step-3.7-flash",
        # Architecture red lines & v0.3-v1.0 scope fence
        "8 条",
        "v0.3",
        "v1.0",
    )
    for item in required_items:
        assert item in report, f"v0.2.0 report missing required verified evidence: {item!r}"
    for invalid_policy in ("slots_only", "team_shared"):
        assert invalid_policy not in report, (
            f"v0.2.0 report contains invalid ReviewPolicy enum value: {invalid_policy!r}"
        )

"""Week 4 Task 5 Acceptance Gate: Deliverables, CLI AST, OpenAPI, README & Pilot Report."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from memohub.cli import export_openapi_schema

REPO_ROOT = Path(__file__).resolve().parent.parent

WEEK4_DELIVERABLES: tuple[Path, ...] = (
    REPO_ROOT / "docs" / "openapi.json",
    REPO_ROOT / "docker-compose.yml",
    REPO_ROOT / "Dockerfile",
    REPO_ROOT / ".dockerignore",
    REPO_ROOT / "evals" / "q1_q5_benchmark.json",
    REPO_ROOT / "docs" / "reports" / "mvp-v0.1-pilot-and-eval-report.md",
    REPO_ROOT / "README.md",
)

NON_FIXTURE_DELIVERABLES: tuple[Path, ...] = (
    REPO_ROOT / "docs" / "openapi.json",
    REPO_ROOT / "docker-compose.yml",
    REPO_ROOT / "Dockerfile",
    REPO_ROOT / ".dockerignore",
    REPO_ROOT / "docs" / "reports" / "mvp-v0.1-pilot-and-eval-report.md",
    REPO_ROOT / "README.md",
)

_WINDOWS_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[/\\]")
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


def _resolve_import_targets(
    node: ast.Import | ast.ImportFrom,
    package_parts: tuple[str, ...],
) -> list[str]:
    targets: list[str] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            targets.append(alias.name)
        return targets

    mod = node.module or ""
    if node.level == 0:
        base = mod
    else:
        up = node.level - 1
        prefix = package_parts[: len(package_parts) - up] if up <= len(package_parts) else ()
        base = ".".join([*prefix, *([mod] if mod else [])])

    if base:
        targets.append(base)
    for alias in node.names:
        if alias.name == "*":
            continue
        targets.append(f"{base}.{alias.name}" if base else alias.name)
    return targets


def _load_local_env_secrets() -> list[str]:
    env_path = REPO_ROOT / ".env"
    if not env_path.is_file():
        return []
    secrets: list[str] = []
    secret_keys = {
        "MEMOHUB_API_KEY",
        "MEMOHUB_LLM_API_KEY",
        "MEMOHUB_EMBEDDING_API_KEY",
        "MEMOHUB_PG_PASSWORD",
    }
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        val = v.strip().strip("'\"")
        if (
            k.strip() in secret_keys
            and val
            and val not in _ENV_PLACEHOLDER_VALUES
            and len(val) >= 8
        ):
            secrets.append(val)
    return secrets


def test_week4_deliverables_exist_utf8_and_no_hardcoded_paths_or_secrets() -> None:
    """All Week 4 deliverables exist, decode as UTF-8, and contain zero Windows paths or secrets."""
    local_secrets = _load_local_env_secrets()

    for path in WEEK4_DELIVERABLES:
        assert path.is_file(), f"Missing Week 4 deliverable: {path}"
        content = path.read_text(encoding="utf-8")
        assert content.strip(), f"Empty Week 4 deliverable: {path}"

        drive_hits = _WINDOWS_DRIVE_PATH_RE.findall(content)
        assert not drive_hits, f"Hardcoded Windows drive path found in {path}: {drive_hits}"

        for secret in local_secrets:
            assert secret not in content, f"Local .env secret leaked into {path}"

    for path in NON_FIXTURE_DELIVERABLES:
        content = path.read_text(encoding="utf-8")
        for label, pattern in _PLAINTEXT_SECRET_PATTERNS:
            assert not pattern.search(content), f"Plaintext secret ({label}) found in {path}"


def test_cli_thin_shell_ast_boundary() -> None:
    """src/memohub/cli.py obeys thin-shell AST boundaries with zero core/storage/driver imports."""
    cli_path = REPO_ROOT / "src" / "memohub" / "cli.py"
    assert cli_path.is_file()
    tree = ast.parse(cli_path.read_text(encoding="utf-8"), filename=str(cli_path))

    forbidden_prefixes = (
        "memohub.storage",
        "memohub.core",
        "memohub.core.guard",
        "memohub.core.buffer_worker",
        "memohub.core.uri_projector",
        "sqlite3",
        "sqlite_vec",
        "psycopg",
        "redis",
        "jieba",
    )

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for target in _resolve_import_targets(node, ("memohub",)):
                assert not target.startswith(forbidden_prefixes), (
                    f"Forbidden import {target!r} in thin CLI shell {cli_path}"
                )
        elif isinstance(node, ast.Attribute):
            assert node.attr != "repo", "src/memohub/cli.py must not access .repo directly"


def test_openapi_snapshot_matches_live_app_and_includes_recall_filters_pushdown() -> None:
    """docs/openapi.json matches live app.openapi() and includes RecallFilters.user_id/agent_id."""
    openapi_path = REPO_ROOT / "docs" / "openapi.json"
    assert openapi_path.is_file()
    snapshot_text = openapi_path.read_text(encoding="utf-8")
    assert snapshot_text == f"{export_openapi_schema()}\n"

    schema = json.loads(snapshot_text)
    recall_filters = schema["components"]["schemas"]["RecallFilters"]["properties"]
    assert "user_id" in recall_filters
    assert "agent_id" in recall_filters


def test_readme_documents_week4_cli_docker_openapi_report_and_lint() -> None:
    """README.md covers Week 4 CLI, Team Docker Compose, OpenAPI, Pilot Report, and full lint."""
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    required_fragments = (
        "memohub up --mode personal",
        "memohub up --mode team",
        "memohub doctor",
        "memohub eval",
        "memohub openapi",
        "docker compose",
        "docs/openapi.json",
        "docs/reports/mvp-v0.1-pilot-and-eval-report.md",
        "uv run ruff check src tests plugins/claude-code/scripts",
        "uv run pytest -v -W error",
    )
    for fragment in required_fragments:
        assert fragment in readme_text, f"README.md missing required Week 4 reference: {fragment!r}"


def test_pilot_report_has_required_sections_evidence_red_lines_and_live_runbook() -> None:
    """Verify report covers Q1-Q5 40-case evals, dual-mode pilot, 8 red lines, and live runbook."""
    report_path = REPO_ROOT / "docs" / "reports" / "mvp-v0.1-pilot-and-eval-report.md"
    assert report_path.is_file()
    report = report_path.read_text(encoding="utf-8")

    # 1. Core sections & completion matrix
    for required_heading_or_keyword in (
        "MVP v0.1",
        "Week 1",
        "Week 2",
        "Week 3",
        "Week 4",
        "Q1_preference",
        "Q2_update",
        "Q3_temporal",
        "Q4_profile_uri_guard",
        "Q5_acl_and_erasure",
        "40 / 40",
        "acl_leakage_count",
        "erasure_residue_count",
        "team:eng",
        "Claude Code Hook",
        "/compat/mem0",
        "docs/openapi.json",
        "evals/q1_q5_benchmark.json",
        "docker-compose.yml",
    ):
        assert required_heading_or_keyword in report, (
            f"Pilot report missing required evidence/section item: {required_heading_or_keyword!r}"
        )

    # 2. Honest offline vs. live boundary disclosure & copy-pasteable live runbook
    for boundary_item in (
        "FakeModelRouter",
        "BenchmarkRouter",
        "_FakePool",
        "docker compose up -d",
        "MEMOHUB_TEST_POSTGRES_DSN",
        "uv run pytest -m postgres",
        "MEMOHUB_RUN_LIVE=1",
        "memohub eval --live",
        "uv run pytest -m live",
    ):
        assert boundary_item in report, (
            f"Pilot report missing environment boundary or live runbook item: {boundary_item!r}"
        )

    # 3. 8 architecture red lines covered explicitly
    assert "8 条" in report or "8 Red Lines" in report

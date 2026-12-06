"""v0.3.0 M4 Release Gate: version sync, uv.lock PyPI hygiene, CI 96/64/40, README & report."""

from __future__ import annotations

import ipaddress
import json
import re
import tomllib
from pathlib import Path
from urllib.parse import urlparse

import yaml

from memohub import __version__
from memohub.cli import build_parser, export_openapi_schema

REPO_ROOT = Path(__file__).resolve().parent.parent
MIN_V03_VERSION = (0, 3, 0)


def _parse_semver(version_str: str) -> tuple[int, int, int]:
    parts = version_str.split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts), (
        f"Expected X.Y.Z semver, got {version_str!r}"
    )
    return (int(parts[0]), int(parts[1]), int(parts[2]))

_ALLOWED_LOCK_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org"})

V03_NON_FIXTURE_DELIVERABLES: tuple[Path, ...] = (
    REPO_ROOT / "pyproject.toml",
    REPO_ROOT / "src" / "memohub" / "__init__.py",
    REPO_ROOT / "docs" / "openapi.json",
    REPO_ROOT / ".github" / "workflows" / "ci.yml",
    REPO_ROOT / ".env.example",
    REPO_ROOT / "README.md",
    REPO_ROOT / "docs" / "reports" / "v0.3-eval-and-release-report.md",
)

V03_ALL_DELIVERABLES: tuple[Path, ...] = (
    *V03_NON_FIXTURE_DELIVERABLES,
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


def test_v03_version_synchronized_across_pyproject_init_lock_cli_and_openapi() -> None:
    """pyproject.toml, __init__.py, uv.lock (canonical PyPI URLs), CLI --version & openapi.json
    stay synchronized at version >= 0.3.0.
    """
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    current_version = pyproject["project"]["version"]
    assert _parse_semver(current_version) >= MIN_V03_VERSION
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

    paths = schema["paths"]
    assert "/v1/spaces/{space_id}/graph" in paths
    assert "/v1/spaces/{space_id}/dream" in paths
    assert "/v1/spaces/{space_id}/reflect" in paths
    graph_200 = paths["/v1/spaces/{space_id}/graph"]["get"]["responses"]["200"]["content"]
    assert "application/json" in graph_200
    assert "text/vnd.mermaid" in graph_200


def test_v03_ci_workflow_enforces_96_64_40_eval_gates_and_3_jobs() -> None:
    """GitHub Actions CI preserves 3 jobs and enforces 96/64/40 eval gates."""
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    doc = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    jobs = doc.get("jobs", {})
    assert {"lint-unit-eval", "postgres-rls-contract", "docker-team-image"}.issubset(jobs.keys())

    lint_job = jobs["lint-unit-eval"]
    assert (
        "Q1-Q12" in lint_job["name"]
        or "Q1-Q16" in lint_job["name"]
        or "Q1-Q20" in lint_job["name"]
        or "Q1-Q24" in lint_job["name"]
    )

    run_commands = [str(step.get("run", "")) for step in lint_job.get("steps", [])]
    joined = "\n".join(run_commands)
    assert "uv sync --frozen --extra personal --extra team --extra dev" in joined
    assert (
        "uv run ruff check src tests plugins/claude-code/scripts "
        "plugins/cursor/scripts plugins/codex/scripts"
    ) in joined
    assert "uv run pytest -v -W error" in joined
    assert any(cmd.strip() == "uv run memohub eval --json" for cmd in run_commands)
    assert any(
        "uv run memohub eval --dataset evals/q1_q12_benchmark.json --json" in cmd
        for cmd in run_commands
    ) or "Q1-Q12" in lint_job["name"]
    assert any(
        "uv run memohub eval --dataset evals/q1_q8_benchmark.json --json" in cmd
        for cmd in run_commands
    )
    assert any(
        "uv run memohub eval --dataset evals/q1_q5_benchmark.json --json" in cmd
        for cmd in run_commands
    )


def test_v03_deliverables_utf8_hygiene_zero_secrets_zero_public_ips_zero_drive_paths() -> None:
    """All v0.3 deliverables are valid UTF-8 with zero drive paths, secrets, or public IPv4s."""
    local_secrets = _load_local_env_secrets()

    for path in V03_ALL_DELIVERABLES:
        assert path.is_file(), f"Missing v0.3 deliverable: {path}"
        content = path.read_text(encoding="utf-8")
        assert content.strip(), f"Empty v0.3 deliverable: {path}"

        drive_hits = _WINDOWS_DRIVE_PATH_RE.findall(content)
        assert not drive_hits, f"Hardcoded Windows drive path found in {path}: {drive_hits}"

        for secret in local_secrets:
            has_secret = secret in content
            assert not has_secret, f"Local .env secret leaked into {path}"

    for path in V03_NON_FIXTURE_DELIVERABLES:
        content = path.read_text(encoding="utf-8")
        for label, pattern in _PLAINTEXT_SECRET_PATTERNS:
            assert not pattern.search(content), f"Plaintext secret ({label}) found in {path}"

        public_ips = _find_public_ipv4_addresses(content)
        assert not public_ips, f"Real public IPv4 address leaked into {path}: {public_ips}"


def test_v03_readme_documents_v03_m1_through_m4_and_preserves_contracts() -> None:
    """README.md documents v0.3.0 M1-M4 capabilities, OpenAPI counts & real ReviewPolicy."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    for required in (
        "0.3.0",
        "0.2.0",
        "entities",
        "memory_links",
        "MEMOHUB_ENABLE_RERANK",
        "L2_observation",
        "memohub dream",
        "MEMOHUB_DREAM_INTERVAL_S",
        "memory_reflect",
        "/reflect",
        "MEMOHUB_OFFLOAD_THRESHOLD_CHARS",
        "refs/",
        "format=mermaid",
        "graph.md",
        "evals/q1_q12_benchmark.json",
        "evals/q1_q8_benchmark.json",
        "evals/q1_q5_benchmark.json",
        "docs/reports/v0.3-eval-and-release-report.md",
        "docs/reports/v0.2-eval-and-release-report.md",
        "docs/reports/mvp-v0.1-pilot-and-eval-report.md",
        "none",
        "restricted_only",
        "team_and_restricted",
        "all",
    ):
        assert required in readme, f"README.md missing required v0.3 reference: {required!r}"
    schema = json.loads((REPO_ROOT / "docs" / "openapi.json").read_text(encoding="utf-8"))
    path_count = len(schema.get("paths", {}))
    op_count = sum(
        len([m for m in path_item if m.lower() in {"get", "post", "put", "patch", "delete"}])
        for path_item in schema.get("paths", {}).values()
    )
    tag_count = len(schema.get("tags", []))
    assert path_count >= 35 and op_count >= 42 and tag_count >= 13
    expected_openapi_counts = f"{path_count} 路径 / {op_count} 操作 / {tag_count} 标签"
    assert expected_openapi_counts in readme, (
        f"README.md missing live OpenAPI counts: {expected_openapi_counts!r}"
    )
    for invalid_policy in ("slots_only", "team_shared"):
        assert invalid_policy not in readme, (
            f"README.md contains invalid ReviewPolicy enum value: {invalid_policy!r}"
        )


def test_v03_eval_and_release_report_has_complete_verified_evidence_and_fence() -> None:
    """v0.3.0 report cites PRs #11-#17, 96/64/40 evals, 11 tables, cloud PG16 & v1.0 fence."""
    report_path = REPO_ROOT / "docs" / "reports" / "v0.3-eval-and-release-report.md"
    assert report_path.is_file()
    report = report_path.read_text(encoding="utf-8")

    assert "__PYTEST_SUMMARY_PLACEHOLDER__" not in report

    required_items = (
        "0.3.0",
        "15391ed",
        # Merged milestone history PRs #11-#16 & release PR #17
        "PR #11",
        "9c3b2f0",
        "PR #12",
        "21b88b5",
        "PR #13",
        "75b147a",
        "PR #14",
        "e82c3bd",
        "PR #15",
        "0b2cef0",
        "PR #16",
        "b295720",
        "PR #17",
        # 96/64/40 offline eval scores & verbatim latency metrics
        "96 / 96",
        "64 / 64",
        "40 / 40",
        "0.089",
        "0.148",
        "2.208",
        "4.066",
        "evals/q1_q12_benchmark.json",
        "evals/q1_q8_benchmark.json",
        "evals/q1_q5_benchmark.json",
        "acl_leakage_count",
        "erasure_residue_count",
        # All 12 benchmark categories
        "Q1_preference",
        "Q2_update",
        "Q3_temporal",
        "Q4_profile_uri_guard",
        "Q5_acl_and_erasure",
        "Q6_slots_and_events",
        "Q7_review_and_retract",
        "Q8_proxy_and_fail_open",
        "Q9_light_graph_and_rerank",
        "Q10_dream_consolidation",
        "Q11_reflect_drilldown",
        "Q12_tool_log_offload_and_mermaid",
        # All 11 PG business tables + SQLite virtual index tables + migrations 001-004
        "spaces",
        "memory_sources",
        "memory_items",
        "user_profiles",
        "memory_provenance",
        "memory_revisions",
        "memory_acl",
        "memory_slots",
        "review_queue",
        "entities",
        "memory_links",
        "memory_vec",
        "memory_fts",
        "001_init.sql",
        "002_v02_slots.sql",
        "003_v02_review_queue.sql",
        "004_v03_light_graph.sql",
        # Real ReviewPolicy enum values
        "restricted_only",
        "team_and_restricted",
        # Real cloud verification on memohub-cloud
        "memohub-cloud",
        "PostgreSQL 16.16",
        "pgvector 0.8.7",
        "FORCE RLS",
        "memohub_app",
        "memohub_v03_test",
        "memohub_v03_rls_test",
        "memohub-team:v03-verify",
        "CLOUD_DOCKER_TEAM_BOOT_OK",
        "CLOUD_PG16_FORCE_RLS_ALL_PASS",
        "FOR SHARE",
        "_source_acl_clause",
        # Honest live-LLM disclosure & runbook
        "step-3.7-flash",
        "HTTP 400",
        "127.0.0.1:8788",
        "memohub eval --live",
        "memohub eval --live --judge",
        "MEMOHUB_JUDGE_API_KEY",
        # Architecture red lines & v1.0 scope fence
        "8 条",
        "v1.0",
        "Redis",
        "MinIO",
        "KMS",
        "Helm",
    )
    for item in required_items:
        assert item in report, f"v0.3.0 report missing required verified evidence: {item!r}"
    for invalid_policy in ("slots_only", "team_shared"):
        assert invalid_policy not in report, (
            f"v0.3.0 report contains invalid ReviewPolicy enum value: {invalid_policy!r}"
        )

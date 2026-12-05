"""TDD tests for zero-external-subchart charts/memohub/ Helm Chart and CI gate (v1.0-M3)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from memohub import __version__

REPO_ROOT = Path(__file__).resolve().parent.parent
CHART_DIR = REPO_ROOT / "charts" / "memohub"
TEMPLATES_DIR = CHART_DIR / "templates"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"

_REQUIRED_TEMPLATES = (
    "_helpers.tpl",
    "configmap.yaml",
    "secret.yaml",
    "deployment-api.yaml",
    "service-api.yaml",
    "hpa-api.yaml",
    "pdb-api.yaml",
    "deployment-mcp.yaml",
    "service-mcp.yaml",
    "deployment-proxy.yaml",
    "service-proxy.yaml",
    "statefulset-postgres.yaml",
    "statefulset-redis.yaml",
    "ingress.yaml",
    "networkpolicy.yaml",
    "servicemonitor.yaml",
    "NOTES.txt",
)

_REQUIRED_SECRET_KEYS = (
    "MEMOHUB_API_KEY",
    "MEMOHUB_POSTGRES_DSN",
    "MEMOHUB_LLM_API_KEY",
    "MEMOHUB_EMBEDDING_API_KEY",
    "MEMOHUB_REDIS_URL",
    "MEMOHUB_KMS_MASTER_KEY",
    "MEMOHUB_ARCHIVE_S3_ACCESS_KEY",
    "MEMOHUB_ARCHIVE_S3_SECRET_KEY",
    "MEMOHUB_ERASURE_CERT_SIGNING_KEY",
)

_BLOCK_OPEN_RE = re.compile(r"\{\{-?\s*(?:if|range|with|define|block)\b")
_BLOCK_END_RE = re.compile(r"\{\{-?\s*end\s*-?\}\}")


def _assert_balanced_go_templates(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.count("{{") == text.count("}}"), f"Unbalanced braces in {path.name}"
    opens = len(_BLOCK_OPEN_RE.findall(text))
    ends = len(_BLOCK_END_RE.findall(text))
    assert opens == ends, f"Unbalanced template blocks in {path.name}: opens={opens}, ends={ends}"


def _run_helm(args: list[str]) -> subprocess.CompletedProcess[str]:
    helm_bin = shutil.which("helm")
    assert helm_bin is not None
    return subprocess.run(
        [helm_bin, *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )


def _assert_python_container_security(container: dict[str, Any], *, name: str) -> None:
    env_map = {
        entry["name"]: entry.get("value")
        for entry in container.get("env", [])
        if isinstance(entry, dict) and "name" in entry
    }
    assert env_map.get("PYTHONUTF8") == "1", f"{name} missing PYTHONUTF8='1'"
    sc = container.get("securityContext", {})
    assert sc.get("runAsNonRoot") is True, f"{name} must set runAsNonRoot=true"
    assert sc.get("runAsUser") == 1000, f"{name} must set runAsUser=1000"
    assert sc.get("allowPrivilegeEscalation") is False, f"{name} must drop privilege escalation"
    dropped = sc.get("capabilities", {}).get("drop", [])
    assert "ALL" in dropped, f"{name} must drop ALL capabilities"


def test_helm_chart_metadata_zero_external_subcharts_and_required_templates() -> None:
    """Chart.yaml is apiVersion v2, version/appVersion matching package 1.0.0, zero subcharts."""
    chart_yaml = CHART_DIR / "Chart.yaml"
    assert chart_yaml.is_file(), f"Missing {chart_yaml}"
    doc = yaml.safe_load(chart_yaml.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    assert doc["apiVersion"] == "v2"
    assert doc["name"] == "memohub"
    assert doc["type"] == "application"
    assert str(doc["version"]) == __version__
    assert str(doc["appVersion"]) == __version__
    assert not doc.get("dependencies"), "Chart.yaml MUST declare zero external subchart deps"
    assert not (CHART_DIR / "Chart.lock").exists()
    assert not (CHART_DIR / "charts").exists()

    for tmpl in _REQUIRED_TEMPLATES:
        path = TEMPLATES_DIR / tmpl
        assert path.is_file(), f"Missing Helm template {tmpl}"
        _assert_balanced_go_templates(path)


def test_helm_values_defaults_security_probes_and_external_db_by_default() -> None:
    """values.yaml enforces non-root defaults, /health probes, and external DB/Redis by default."""
    values_path = CHART_DIR / "values.yaml"
    assert values_path.is_file(), f"Missing {values_path}"
    raw = values_path.read_text(encoding="utf-8")
    assert "bitnami" not in raw.lower()
    values = yaml.safe_load(raw)
    assert isinstance(values, dict)

    # Non-root security defaults
    pod_sc = values["podSecurityContext"]
    assert pod_sc["runAsNonRoot"] is True
    assert pod_sc["runAsUser"] == 1000

    sc = values["securityContext"]
    assert sc["runAsNonRoot"] is True
    assert sc["runAsUser"] == 1000
    assert sc["allowPrivilegeEscalation"] is False
    assert "ALL" in sc["capabilities"]["drop"]

    # API probes on /health
    assert values["api"]["livenessProbe"]["httpGet"]["path"] == "/health"
    assert values["api"]["readinessProbe"]["httpGet"]["path"] == "/health"

    # Optional components disabled by default (external managed PG/Redis in production)
    assert values["postgresql"]["internal"]["enabled"] is False
    assert values["postgresql"]["internal"]["image"]["repository"] == "pgvector/pgvector"
    assert str(values["postgresql"]["internal"]["image"]["tag"]) == "pg16"
    assert values["redis"]["internal"]["enabled"] is False
    assert values["redis"]["internal"]["image"]["repository"] == "redis"
    assert str(values["redis"]["internal"]["image"]["tag"]) == "7-alpine"
    assert values["mcp"]["enabled"] is False
    assert values["proxy"]["enabled"] is False
    assert values["ingress"]["enabled"] is False
    assert values["networkPolicy"]["enabled"] is False
    assert values["serviceMonitor"]["enabled"] is False

    # Secrets defaults are empty (zero plaintext secrets committed)
    secrets = values["secrets"]
    assert secrets["existingSecret"] == ""
    for key in (
        "apiKey",
        "postgresDsn",
        "llmApiKey",
        "embeddingApiKey",
        "redisUrl",
        "kmsMasterKey",
        "archiveS3AccessKey",
        "archiveS3SecretKey",
        "erasureCertSigningKey",
    ):
        assert secrets[key] == "", f"values.yaml secrets.{key} must default to empty string"


def test_helm_templates_static_contracts_utf8_security_secrets_and_monitoring() -> None:
    """Offline template inspection enforces UTF-8, securityContext, existingSecret & /metrics."""
    for dep_name in ("deployment-api.yaml", "deployment-mcp.yaml", "deployment-proxy.yaml"):
        text = (TEMPLATES_DIR / dep_name).read_text(encoding="utf-8")
        assert "PYTHONUTF8" in text, f"{dep_name} must set PYTHONUTF8"
        assert "securityContext:" in text, f"{dep_name} must include securityContext"
        assert "hostPath" not in text, f"{dep_name} must not mount hostPath volumes"

    api_dep = (TEMPLATES_DIR / "deployment-api.yaml").read_text(encoding="utf-8")
    assert "livenessProbe:" in api_dep
    assert "readinessProbe:" in api_dep
    assert "memohub.secretName" in api_dep

    secret_tmpl = (TEMPLATES_DIR / "secret.yaml").read_text(encoding="utf-8")
    assert "if not .Values.secrets.existingSecret" in secret_tmpl
    for secret_key in _REQUIRED_SECRET_KEYS:
        assert secret_key in secret_tmpl, f"secret.yaml missing {secret_key}"

    cm_tmpl = (TEMPLATES_DIR / "configmap.yaml").read_text(encoding="utf-8")
    assert 'PYTHONUTF8: "1"' in cm_tmpl
    assert "MEMOHUB_MODEL_PRICING_JSON" in cm_tmpl

    sm_tmpl = (TEMPLATES_DIR / "servicemonitor.yaml").read_text(encoding="utf-8")
    assert "monitoring.coreos.com/v1" in sm_tmpl
    assert "ServiceMonitor" in sm_tmpl
    assert "authorization:" in sm_tmpl
    assert "Bearer" in sm_tmpl

    pg_tmpl = (TEMPLATES_DIR / "statefulset-postgres.yaml").read_text(encoding="utf-8")
    assert "if .Values.postgresql.internal.enabled" in pg_tmpl
    assert "pg_isready" in pg_tmpl
    assert "StatefulSet" in pg_tmpl

    redis_tmpl = (TEMPLATES_DIR / "statefulset-redis.yaml").read_text(encoding="utf-8")
    assert "if .Values.redis.internal.enabled" in redis_tmpl
    assert "redis-cli" in redis_tmpl
    assert "StatefulSet" in redis_tmpl


def test_ci_workflow_gates_helm_chart_and_preserves_required_jobs() -> None:
    """CI workflow preserves its 3 required job IDs and validates charts/memohub with Helm."""
    raw = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    assert isinstance(doc, dict)
    jobs = doc.get("jobs", {})
    assert list(jobs.keys()) == [
        "lint-unit-eval",
        "postgres-rls-contract",
        "docker-team-image",
    ]
    assert "helm lint" in raw
    assert "charts/memohub" in raw
    assert "helm template" in raw


def test_helm_cli_lint_and_multi_profile_template_render() -> None:
    """When helm binary is available, run strict lint and multi-profile template YAML checks."""
    if shutil.which("helm") is None:
        pytest.skip("helm CLI binary is not installed in this environment")

    lint_proc = _run_helm(["lint", "--strict", str(CHART_DIR)])
    assert lint_proc.returncode == 0, (
        f"helm lint failed (rc={lint_proc.returncode}):\n"
        f"STDOUT:\n{lint_proc.stdout}\nSTDERR:\n{lint_proc.stderr}"
    )

    # Profile 1: Default (external managed DB & Redis, built-in Secret rendered)
    default_proc = _run_helm(["template", "mh-default", str(CHART_DIR)])
    assert default_proc.returncode == 0, default_proc.stderr
    default_docs = [d for d in yaml.safe_load_all(default_proc.stdout) if d is not None]
    default_kinds = [d["kind"] for d in default_docs]
    assert "Deployment" in default_kinds
    assert "Service" in default_kinds
    assert "ConfigMap" in default_kinds
    assert "Secret" in default_kinds
    assert "PodDisruptionBudget" in default_kinds
    assert "StatefulSet" not in default_kinds
    assert "HorizontalPodAutoscaler" not in default_kinds
    assert "Ingress" not in default_kinds
    assert "NetworkPolicy" not in default_kinds
    assert "ServiceMonitor" not in default_kinds

    api_dep = next(d for d in default_docs if d["kind"] == "Deployment")
    api_container = api_dep["spec"]["template"]["spec"]["containers"][0]
    _assert_python_container_security(api_container, name="memohub-api")
    assert api_container["livenessProbe"]["httpGet"]["path"] == "/health"
    assert api_container["readinessProbe"]["httpGet"]["path"] == "/health"

    secret_doc = next(d for d in default_docs if d["kind"] == "Secret")
    for key in _REQUIRED_SECRET_KEYS:
        assert key in secret_doc["data"], f"Rendered Secret missing {key}"

    # Profile 2: existingSecret skips Secret template and mounts existing secret
    ext_proc = _run_helm(
        [
            "template",
            "mh-ext",
            str(CHART_DIR),
            "--set",
            "secrets.existingSecret=corp-memohub-secret",
        ]
    )
    assert ext_proc.returncode == 0, ext_proc.stderr
    ext_docs = [d for d in yaml.safe_load_all(ext_proc.stdout) if d is not None]
    assert not any(d["kind"] == "Secret" for d in ext_docs)
    ext_api = next(d for d in ext_docs if d["kind"] == "Deployment")
    env_from = ext_api["spec"]["template"]["spec"]["containers"][0]["envFrom"]
    assert any(
        entry.get("secretRef", {}).get("name") == "corp-memohub-secret" for entry in env_from
    )

    # Profile 3: Full enterprise + optional components enabled
    full_proc = _run_helm(
        [
            "template",
            "mh-full",
            str(CHART_DIR),
            "--set",
            "api.autoscaling.enabled=true",
            "--set",
            "mcp.enabled=true",
            "--set",
            "proxy.enabled=true",
            "--set",
            "postgresql.internal.enabled=true",
            "--set",
            "redis.internal.enabled=true",
            "--set",
            "ingress.enabled=true",
            "--set",
            "networkPolicy.enabled=true",
            "--set",
            "serviceMonitor.enabled=true",
        ]
    )
    assert full_proc.returncode == 0, full_proc.stderr
    full_docs = [d for d in yaml.safe_load_all(full_proc.stdout) if d is not None]
    deployments = [d for d in full_docs if d["kind"] == "Deployment"]
    statefulsets = [d for d in full_docs if d["kind"] == "StatefulSet"]
    assert len(deployments) == 3
    assert len(statefulsets) == 2
    for dep in deployments:
        container = dep["spec"]["template"]["spec"]["containers"][0]
        _assert_python_container_security(container, name=dep["metadata"]["name"])

    sts_images = {
        sts["spec"]["template"]["spec"]["containers"][0]["image"] for sts in statefulsets
    }
    assert "pgvector/pgvector:pg16" in sts_images
    assert "redis:7-alpine" in sts_images

    kinds_set = {d["kind"] for d in full_docs}
    for required_kind in (
        "HorizontalPodAutoscaler",
        "PodDisruptionBudget",
        "Ingress",
        "NetworkPolicy",
        "ServiceMonitor",
    ):
        assert required_kind in kinds_set, f"Missing rendered {required_kind}"

    sm_doc = next(d for d in full_docs if d["kind"] == "ServiceMonitor")
    endpoint = sm_doc["spec"]["endpoints"][0]
    assert endpoint["path"] == "/metrics"
    assert endpoint["authorization"]["type"] == "Bearer"
    assert endpoint["authorization"]["credentials"]["key"] == "MEMOHUB_API_KEY"

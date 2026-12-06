"""Contract tests for the portable Agent Plugins 1.0 package under packages/agent-plugin/."""

from __future__ import annotations

import json
import re
from pathlib import Path

from memohub.mcp_server.server import create_mcp_server

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "packages" / "agent-plugin"

_FORBIDDEN_LICENSE_TERMS = ("openviking", "agpl", "memt-1.0", "polyform")
_WINDOWS_DRIVE_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\|/(?!/))")


def _read_utf8(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _parse_yaml_frontmatter(markdown_text: str) -> dict[str, str]:
    """Parse simple key: value YAML frontmatter from a SKILL.md document."""
    lines = markdown_text.splitlines()
    assert lines and lines[0].strip() == "---", "SKILL.md must start with YAML frontmatter '---'"
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    assert end_idx is not None, "SKILL.md YAML frontmatter must be closed with '---'"

    parsed: dict[str, str] = {}
    for raw_line in lines[1:end_idx]:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assert ":" in line, f"Invalid frontmatter line: {raw_line!r}"
        key, value = line.split(":", 1)
        parsed[key.strip()] = value.strip().strip('"').strip("'")
    return parsed


def _assert_clean_bundle_file(path: Path) -> str:
    text = _read_utf8(path)
    lowered = text.lower()
    for term in _FORBIDDEN_LICENSE_TERMS:
        assert term not in lowered, f"Forbidden term {term!r} found in {path}"
    assert not _WINDOWS_DRIVE_RE.search(text), (
        f"Hardcoded Windows drive path found in {path}: {text}"
    )
    return text


async def test_agent_plugin_manifests_and_mcp_configs() -> None:
    """Validate plugin.json, mcp.json (Personal stdio), and mcp.team.json (Team Streamable HTTP)."""
    plugin_path = PLUGIN_DIR / "plugin.json"
    mcp_path = PLUGIN_DIR / "mcp.json"
    mcp_team_path = PLUGIN_DIR / "mcp.team.json"

    assert plugin_path.is_file(), "plugin.json must exist"
    assert mcp_path.is_file(), "mcp.json must exist"
    assert mcp_team_path.is_file(), "mcp.team.json must exist"

    plugin_data = json.loads(_assert_clean_bundle_file(plugin_path))
    assert plugin_data["name"] == "memohub"
    assert plugin_data["version"] == "0.1.0"
    assert isinstance(plugin_data.get("description"), str) and plugin_data["description"].strip()
    assert plugin_data.get("license") == "MIT"
    assert plugin_data.get("skills") == ["skills/memohub-memory"]
    assert plugin_data.get("mcp") == "mcp.json"
    assert isinstance(plugin_data.get("keywords"), list) and len(plugin_data["keywords"]) > 0
    assert plugin_data.get("harnesses") == [
        "cursor",
        "antigravity",
        "codex",
        "opencode",
        "claude-code",
    ]

    for rel_skill in plugin_data["skills"]:
        skill_dir = PLUGIN_DIR / rel_skill
        assert skill_dir.is_dir(), f"Referenced skill dir missing: {skill_dir}"
        assert (skill_dir / "SKILL.md").is_file(), f"SKILL.md missing in {skill_dir}"

    mcp_rel = PLUGIN_DIR / plugin_data["mcp"]
    assert mcp_rel.is_file(), f"Referenced mcp config missing: {mcp_rel}"

    # Personal stdio config
    mcp_data = json.loads(_assert_clean_bundle_file(mcp_path))
    srv = mcp_data["mcpServers"]["memohub"]
    assert srv["command"] == "uv"
    assert srv["args"] == [
        "run",
        "--directory",
        "../..",
        "python",
        "-X",
        "utf8",
        "-m",
        "memohub.mcp_server.server",
        "--transport",
        "stdio",
    ]
    env = srv["env"]
    assert env["PYTHONUTF8"] == "1"
    assert env["MEMOHUB_URL"] == "http://127.0.0.1:8765"
    assert env["MEMOHUB_TENANT_ID"] == "local"
    assert env["MEMOHUB_SPACE_ID"] == "personal:owner"
    assert env["MEMOHUB_USER_ID"] == "owner"
    assert env["MEMOHUB_AGENT_ID"] == "mcp-client"

    # Team Streamable HTTP config
    team_data = json.loads(_assert_clean_bundle_file(mcp_team_path))
    team_srv = team_data["mcpServers"]["memohub"]
    assert team_srv["transport"] == "streamable-http"
    assert team_srv["url"].endswith("/mcp")
    assert team_srv["url"] == "http://127.0.0.1:8766/mcp"
    headers = team_srv["headers"]
    assert isinstance(headers, dict)
    auth_header = headers.get("Authorization", "")
    assert auth_header.startswith("Bearer ") and len(auth_header) > len("Bearer ")


def _extract_tool_sections(markdown_text: str) -> dict[str, str]:
    """Split SKILL.md '### ' subsections keyed by tool name."""
    sections: dict[str, str] = {}
    current_tool: str | None = None
    buffer: list[str] = []
    for line in markdown_text.splitlines():
        if line.startswith("### "):
            if current_tool is not None:
                sections[current_tool] = "\n".join(buffer)
            match = re.search(r"`(memory_[a-z_]+)`", line)
            current_tool = match.group(1) if match else None
            buffer = [line]
        elif current_tool is not None:
            if line.startswith("## ") or line.strip() == "---":
                sections[current_tool] = "\n".join(buffer)
                current_tool = None
                buffer = []
            else:
                buffer.append(line)
    if current_tool is not None:
        sections[current_tool] = "\n".join(buffer)
    return sections


async def test_skill_md_matches_registered_mcp_tools_without_drift() -> None:
    """Assert SKILL.md YAML frontmatter and tool/parameter docs match create_mcp_server()."""
    skill_path = PLUGIN_DIR / "skills" / "memohub-memory" / "SKILL.md"
    assert skill_path.is_file()

    content = _assert_clean_bundle_file(skill_path)
    frontmatter = _parse_yaml_frontmatter(content)
    assert frontmatter.get("name") == "memohub-memory"
    assert frontmatter.get("description", "").strip()

    live_tools = await create_mcp_server().list_tools()
    live_tool_names = {tool.name for tool in live_tools}
    assert live_tool_names == {
        "memory_profile",
        "memory_recall",
        "memory_retain",
        "memory_browse",
        "memory_forget",
        "memory_slot_get",
        "memory_slot_set",
        "memory_review_list",
        "memory_review_decide",
        "memory_reflect",
        "memory_erasure_certificate",
        "memory_grep",
        "memory_compact_context",
        "memory_read_attachment",
        "memory_connector_status",
    }

    tool_sections = _extract_tool_sections(content)
    assert set(tool_sections) == live_tool_names, (
        f"Expected ### tool sections for {sorted(live_tool_names)}, got {sorted(tool_sections)}"
    )

    for tool in live_tools:
        section = tool_sections[tool.name]
        assert tool.name in section
        props = tool.input_schema.get("properties", {})
        for param_name in props:
            assert f"`{param_name}`" in section, (
                f"Parameter {param_name!r} of tool {tool.name!r} missing from its ### section"
            )

    key_params = (
        "as_of",
        "budget_tokens",
        "visibility",
        "occurred_at",
        "tier",
        "list_children",
        "memory_id",
        "subject_id",
    )
    for param in key_params:
        assert param in content, f"Key parameter {param!r} missing from SKILL.md"

    # FactType enum values documented in memory_recall
    recall_section = tool_sections["memory_recall"]
    for fact_type in ("world", "experience", "preference", "procedure"):
        assert f"`{fact_type}`" in recall_section, (
            f"FactType {fact_type!r} missing from memory_recall section"
        )

    # Canonical mem:// paths (never broken mem://personal/owner/preferences)
    assert "mem://personal/owner/preferences" not in content
    assert "mem://personal/owner/memories/" in content
    assert "mem://personal/owner/profile/static.md" in content

    # uri_hint must clarify full unique mem:// URI semantics
    retain_section = tool_sections["memory_retain"]
    assert "mem://personal/owner/memories/" in retain_section
    assert "mem://team/" in retain_section

    # memory_forget space_id=None semantics + dry_run/issue_certificate docs
    forget_section = tool_sections["memory_forget"]
    assert "admin" in forget_section and "个人空间" in forget_section
    assert "dry_run" in forget_section
    assert "issue_certificate" in forget_section

    # memory_erasure_certificate must document HMAC-SHA256 verification and zero plaintext PII
    cert_section = tool_sections["memory_erasure_certificate"]
    assert "HMAC-SHA256" in cert_section
    assert "subject_id_hash" in cert_section
    assert "verify" in cert_section

    # memory_grep must document ACL/RLS exact/regex grep & ReDoS guard
    grep_section = tool_sections["memory_grep"]
    assert "pattern" in grep_section
    assert "regex" in grep_section
    assert "ACL" in grep_section or "RLS" in grep_section

    # memory_reflect must document default read-only, 0..3 hops, integer citations & write guards
    reflect_section = tool_sections["memory_reflect"]
    assert "只读" in reflect_section
    assert "save_as_observation" in reflect_section
    assert "0..3" in reflect_section
    assert "1..M" in reflect_section
    assert "WriteGuard" in reflect_section
    assert "review_policy" in reflect_section

    # 4-tier visibility, L0/L1/L2 progressive browsing, shared space_id, and PII safety
    for vis in ("private", "team", "restricted", "agent"):
        assert vis in content, f"Visibility tier {vis!r} missing from SKILL.md"
    for tier in ("L0", "L1", "L2", "mem://"):
        assert tier in content, f"Progressive browsing token {tier!r} missing from SKILL.md"
    assert "space_id" in content
    assert "Hook" in content or "hook" in content
    assert "PII" in content or "密钥" in content


def test_agent_plugin_readme_covers_multi_harness_install() -> None:
    """Verify README.md documents multi-harness mounting and Windows UTF-8 notes."""
    readme_path = PLUGIN_DIR / "README.md"
    assert readme_path.is_file(), "packages/agent-plugin/README.md must exist"

    content = _assert_clean_bundle_file(readme_path)
    lowered = content.lower()

    for harness in ("cursor", "antigravity", "codex", "opencode"):
        assert harness in lowered, f"Harness {harness!r} missing from README.md"
    assert "claude code" in lowered or "claude-code" in lowered, (
        "Claude Code missing from README.md"
    )

    assert "stdio" in lowered
    assert "streamable-http" in lowered
    assert "mcp.json" in content
    assert "mcp.team.json" in content
    assert "/mcp" in content
    assert "PYTHONUTF8=1" in content or "python -X utf8" in content
    assert "Windows" in content or "windows" in lowered
    assert "15 个 MCP 工具" in content
    assert "memory_compact_context" in content
    assert "memory_read_attachment" in content
    assert "memory_connector_status" in content
    assert "memory_reflect" in content
    assert "memory_erasure_certificate" in content
    assert "memory_grep" in content

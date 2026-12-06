"""Dedicated thin-shell AST architecture boundary gate (AGENTS.md §1.4 & v1.0-M1)."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_THIN_SHELL_IMPORTS: tuple[str, ...] = (
    "memohub.core",
    "memohub.storage",
    "sqlite3",
    "sqlite_vec",
    "psycopg",
    "redis",
    "jieba",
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


def _matches_forbidden(target: str, forbidden_roots: tuple[str, ...]) -> bool:
    return any(target == root or target.startswith(f"{root}.") for root in forbidden_roots)


def _dynamic_import_target(node: ast.Call) -> str | None:
    """Extract constant module name from importlib.import_module(...) or __import__(...)."""
    func = node.func
    is_dynamic_import = (
        (isinstance(func, ast.Name) and func.id in {"__import__", "import_module"})
        or (isinstance(func, ast.Attribute) and func.attr == "import_module")
    )
    if not is_dynamic_import or not node.args:
        return None
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value
    return None


def find_thin_shell_violations(
    source: str,
    *,
    package_parts: tuple[str, ...] = (),
    extra_forbidden: tuple[str, ...] = (),
    allow_dynamic_imports: tuple[str, ...] = (),
    filename: str = "<string>",
) -> list[str]:
    """Return AST boundary violations (static/dynamic forbidden imports or `.repo` access)."""
    tree = ast.parse(source, filename=filename)
    forbidden = (*FORBIDDEN_THIN_SHELL_IMPORTS, *extra_forbidden)
    violations: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for target in _resolve_import_targets(node, package_parts):
                if _matches_forbidden(target, forbidden):
                    violations.append(f"forbidden import {target!r} in {filename}")
        elif isinstance(node, ast.Call):
            dyn_target = _dynamic_import_target(node)
            if (
                dyn_target is not None
                and dyn_target not in allow_dynamic_imports
                and _matches_forbidden(dyn_target, forbidden)
            ):
                violations.append(f"forbidden dynamic import {dyn_target!r} in {filename}")
        elif isinstance(node, ast.Attribute):
            if node.attr == "repo":
                violations.append(f"forbidden .repo access in {filename}")

    return violations


def test_all_thin_shells_obey_ast_boundaries_including_redis() -> None:
    """Every thin shell (MCP, Proxy, Adapters, Console, CLI, compat_mem0, Hooks) forbids core/DB."""
    for shell_dir, extra_forbidden in (
        (REPO_ROOT / "src" / "memohub" / "mcp_server", ()),
        (REPO_ROOT / "src" / "memohub" / "proxy", ()),
        (REPO_ROOT / "src" / "memohub" / "adapters", ("agentscope",)),
        (REPO_ROOT / "src" / "memohub" / "console", ("memohub.api", "memohub.models")),
        (REPO_ROOT / "src" / "memohub" / "bash_shell", ()),
        (REPO_ROOT / "src" / "memohub" / "connectors", ()),
    ):
        py_files = sorted(shell_dir.rglob("*.py"))
        assert py_files, f"Expected thin-shell Python files under {shell_dir}"
        for py_path in py_files:
            pkg_parts = py_path.relative_to(REPO_ROOT / "src").parent.parts
            violations = find_thin_shell_violations(
                py_path.read_text(encoding="utf-8"),
                package_parts=pkg_parts,
                extra_forbidden=extra_forbidden,
                filename=str(py_path),
            )
            assert not violations, "; ".join(violations)

    for single_file, pkg_parts, allow_dyn in (
        (
            REPO_ROOT / "src" / "memohub" / "cli.py",
            ("memohub",),
            ("sqlite3", "sqlite_vec"),
        ),
        (REPO_ROOT / "src" / "memohub" / "api" / "compat_mem0.py", ("memohub", "api"), ()),
    ):
        assert single_file.is_file(), f"Missing thin-shell file {single_file}"
        violations = find_thin_shell_violations(
            single_file.read_text(encoding="utf-8"),
            package_parts=pkg_parts,
            allow_dynamic_imports=allow_dyn,
            filename=str(single_file),
        )
        assert not violations, "; ".join(violations)

    for scripts_dir, required_script in (
        (REPO_ROOT / "plugins" / "claude-code" / "scripts", "memohub_hook.py"),
        (REPO_ROOT / "plugins" / "cursor" / "scripts", "memohub_cursor_hook.py"),
        (REPO_ROOT / "plugins" / "codex" / "scripts", "memohub_codex_notify.py"),
    ):
        py_files = sorted(scripts_dir.glob("*.py"))
        assert (scripts_dir / required_script) in py_files
        for py_path in py_files:
            source = py_path.read_text(encoding="utf-8")
            violations = find_thin_shell_violations(
                source,
                package_parts=(),
                extra_forbidden=("memohub",),
                filename=str(py_path),
            )
            assert not violations, "; ".join(violations)

            tree = ast.parse(source, filename=str(py_path))
            imported_roots = {
                target.split(".", 1)[0]
                for node in ast.walk(tree)
                if isinstance(node, (ast.Import, ast.ImportFrom))
                for target in _resolve_import_targets(node, ())
            }
            non_stdlib = imported_roots - sys.stdlib_module_names
            assert not non_stdlib, (
                f"{py_path.name} must use strictly stdlib modules, found: {sorted(non_stdlib)}"
            )


def test_thin_shell_ast_gate_catches_redis_core_and_repo_violations() -> None:
    """Self-test proving the AST gate catches `redis`, `memohub.core`, and `.repo`."""
    assert find_thin_shell_violations("import redis\n")
    assert find_thin_shell_violations("import redis.asyncio as aioredis\n")
    assert find_thin_shell_violations("from redis.asyncio import Redis\n")
    assert find_thin_shell_violations('importlib.import_module("redis")\n')
    assert find_thin_shell_violations('importlib.import_module("redis.asyncio")\n')
    assert find_thin_shell_violations('__import__("redis")\n')
    assert find_thin_shell_violations("from memohub.core.cache_lock import RedisHotCache\n")
    assert find_thin_shell_violations(
        "from ..core import cache_lock\n",
        package_parts=("memohub", "api"),
    )
    assert find_thin_shell_violations("x = engine.repo.get_profile()\n")
    assert not find_thin_shell_violations("import httpx\nimport json\n")

"""Cross-platform zero-kernel mem:// virtual filesystem CLI thin shell (`memohub-bash`)."""

from __future__ import annotations

import argparse
import sys

from memohub.bash_shell.client import BashShellConfig, MemoHubHttpClient
from memohub.bash_shell.commands import run_fs_command

__all__ = ["BashShellConfig", "MemoHubHttpClient", "main", "run_fs_command"]


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def _extract_global_options(argv: list[str]) -> tuple[BashShellConfig, list[str]]:
    defaults = BashShellConfig.from_env()
    parser = argparse.ArgumentParser(
        prog="memohub-bash",
        description="Cross-platform zero-kernel mem:// virtual filesystem shell (pure HTTP)",
        add_help=False,
    )
    parser.add_argument("--base-url", default=defaults.base_url)
    parser.add_argument("--api-key", default=defaults.api_key)
    parser.add_argument("--tenant-id", default=defaults.tenant_id)
    parser.add_argument("--space", default=defaults.space_id)
    parser.add_argument("--user-id", default=defaults.user_id)
    parser.add_argument("--agent-id", default=defaults.agent_id)
    parser.add_argument("--roles", default=defaults.roles)
    parser.add_argument("--timeout", type=float, default=defaults.timeout_s)
    known, remaining = parser.parse_known_args(argv)
    cfg = BashShellConfig(
        base_url=known.base_url,
        api_key=known.api_key,
        tenant_id=known.tenant_id,
        space_id=known.space,
        user_id=known.user_id,
        agent_id=known.agent_id,
        roles=known.roles,
        timeout_s=known.timeout,
    )
    return cfg, remaining


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if not raw_argv or raw_argv[0] in {"-h", "--help"}:
        print(
            "Usage: memohub-bash [--base-url URL] [--space SPACE] "
            "<ls|tree|cat|grep|profile|tags> [args...]"
        )
        return 0
    cfg, cmd_argv = _extract_global_options(raw_argv)
    with MemoHubHttpClient(cfg) as client:
        code, output = run_fs_command(client, cmd_argv)
    if output:
        stream = sys.stderr if code != 0 else sys.stdout
        print(output, file=stream)
    return code


if __name__ == "__main__":
    sys.exit(main())

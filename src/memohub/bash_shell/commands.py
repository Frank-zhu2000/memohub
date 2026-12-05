"""Cross-platform Unix-like virtual-FS commands over MemoHub HTTP REST API."""

from __future__ import annotations

import argparse
import json
from typing import Any

from memohub.bash_shell.client import BashShellError, MemoHubHttpClient

_MAX_TREE_DEPTH = 5
_MAX_TREE_NODES = 200


def _build_ls_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="memohub-bash ls", add_help=True)
    p.add_argument("uri", nargs="?", default="mem://")
    p.add_argument("--as-of", default=None)
    p.add_argument("--json", action="store_true", default=False, dest="as_json")
    return p


def _build_tree_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="memohub-bash tree", add_help=True)
    p.add_argument("uri", nargs="?", default="mem://")
    p.add_argument("--depth", type=int, default=3)
    p.add_argument("--as-of", default=None)
    return p


def _build_cat_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="memohub-bash cat", add_help=True)
    p.add_argument("uri")
    p.add_argument("--tier", choices=("L0", "L1", "L2"), default="L2")
    p.add_argument("--as-of", default=None)
    p.add_argument("--json", action="store_true", default=False, dest="as_json")
    return p


def _build_grep_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="memohub-bash grep", add_help=True)
    p.add_argument("-F", "--fixed-strings", action="store_true", default=False)
    p.add_argument("-E", "--extended-regexp", "--regex", action="store_true", default=False)
    p.add_argument("-n", "--line-number", action="store_true", default=False)
    p.add_argument("-s", "--case-sensitive", action="store_true", default=False)
    p.add_argument("-i", "--ignore-case", action="store_true", default=False)
    p.add_argument(
        "--mode",
        choices=("memories", "resources", "hybrid"),
        default="hybrid",
        help="Search mode when running semantic grep via /recall (default: hybrid)",
    )
    p.add_argument("--tag", action="append", default=None)
    p.add_argument("--as-of", default=None)
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--json", action="store_true", default=False, dest="as_json")
    p.add_argument("pattern", help="Semantic query or exact/regex pattern")
    p.add_argument("uri", nargs="?", default="mem://")
    return p


def _build_profile_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="memohub-bash profile", add_help=True)
    p.add_argument("subject_id", nargs="?", default=None)
    p.add_argument("--json", action="store_true", default=False, dest="as_json")
    return p


def _build_tags_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="memohub-bash tags", add_help=True)
    p.add_argument("--prefix", default=None)
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--json", action="store_true", default=False, dest="as_json")
    return p


def _render_tree(
    client: MemoHubHttpClient,
    root_uri: str,
    *,
    max_depth: int,
    as_of: str | None,
) -> str:
    capped_depth = max(1, min(max_depth, _MAX_TREE_DEPTH))
    lines = [root_uri]
    visited = 0

    def _walk(uri: str, prefix: str, depth: int) -> None:
        nonlocal visited
        if depth > capped_depth or visited >= _MAX_TREE_NODES:
            return
        data = client.uri_ls(uri, as_of=as_of)
        nodes: list[dict[str, Any]] = list(data.get("nodes", []))
        for idx, node in enumerate(nodes):
            if visited >= _MAX_TREE_NODES:
                lines.append(f"{prefix}... (truncated)")
                return
            visited += 1
            is_last = idx == len(nodes) - 1
            branch = "`-- " if is_last else "|-- "
            name = str(node.get("name", ""))
            kind = str(node.get("kind", "file"))
            suffix = "/" if kind == "dir" else ""
            lines.append(f"{prefix}{branch}{name}{suffix}")
            if kind == "dir" and depth < capped_depth:
                child_prefix = f"{prefix}{'    ' if is_last else '|   '}"
                _walk(str(node.get("uri", "")), child_prefix, depth + 1)

    _walk(root_uri, "", 1)
    return "\n".join(lines)


def run_fs_command(client: MemoHubHttpClient, argv: list[str]) -> tuple[int, str]:
    """Execute one virtual-FS command (`ls`/`tree`/`cat`/`grep`/`profile`/`tags`) via REST."""
    if not argv:
        return (
            2,
            "Usage: memohub-bash <ls|tree|cat|grep|profile|tags> [args...]",
        )
    cmd = argv[0].strip().lower()
    rest = argv[1:]
    try:
        if cmd == "ls":
            args = _build_ls_parser().parse_args(rest)
            data = client.uri_ls(args.uri, as_of=args.as_of)
            if args.as_json:
                return 0, json.dumps(data, ensure_ascii=False, indent=2)
            out_lines: list[str] = []
            for node in data.get("nodes", []):
                suffix = "/" if node.get("kind") == "dir" else ""
                abstract = str(node.get("abstract_l0") or "").strip()
                name_part = f"{node.get('name', '')}{suffix}"
                out_lines.append(f"{name_part}\t{abstract}" if abstract else name_part)
            return 0, "\n".join(out_lines)

        if cmd == "tree":
            args = _build_tree_parser().parse_args(rest)
            return 0, _render_tree(
                client, args.uri, max_depth=args.depth, as_of=args.as_of
            )

        if cmd == "cat":
            args = _build_cat_parser().parse_args(rest)
            data = client.uri_read(args.uri, tier=args.tier, as_of=args.as_of)
            if args.as_json:
                return 0, json.dumps(data, ensure_ascii=False, indent=2)
            return 0, str(data.get("content", ""))

        if cmd == "grep":
            args = _build_grep_parser().parse_args(rest)
            use_exact_grep = bool(
                args.fixed_strings or args.extended_regexp or args.line_number
            )
            if use_exact_grep:
                data = client.uri_grep(
                    args.pattern,
                    uri_prefix=args.uri,
                    regex=bool(args.extended_regexp),
                    case_sensitive=bool(args.case_sensitive and not args.ignore_case),
                    as_of=args.as_of,
                    limit=args.limit,
                )
                if args.as_json:
                    return 0, json.dumps(data, ensure_ascii=False, indent=2)
                lines = [
                    f"{m.get('uri')}:{m.get('start_line')}:{m.get('snippet')}"
                    for m in data.get("matches", [])
                ]
                return 0, "\n".join(lines)

            # Default semantic grep routes to hybrid /recall
            data = client.recall(
                args.pattern,
                uri_prefix=args.uri,
                search_mode=args.mode,
                top_k=args.limit,
                tags=args.tag,
                as_of=args.as_of,
            )
            if args.as_json:
                return 0, json.dumps(data, ensure_ascii=False, indent=2)
            lines = []
            for item in data.get("items", []):
                lines.append(f"[memory] {item.get('uri_path')}: {item.get('text')}")
            for chk in data.get("resource_chunks", []):
                lines.append(
                    f"[resource] {chk.get('uri_path')}:{chk.get('start_line')}: "
                    f"{str(chk.get('text', '')).splitlines()[0] if chk.get('text') else ''}"
                )
            return 0, "\n".join(lines)

        if cmd == "profile":
            args = _build_profile_parser().parse_args(rest)
            data = client.profile(subject_id=args.subject_id)
            if args.as_json:
                return 0, json.dumps(data, ensure_ascii=False, indent=2)
            if data.get("rendered_md"):
                return 0, str(data["rendered_md"])
            static = [f"- {x}" for x in data.get("static_facts", [])]
            dynamic = [f"- {x}" for x in data.get("dynamic_context", [])]
            return 0, "\n".join(["# Static", *static, "# Dynamic", *dynamic])

        if cmd == "tags":
            args = _build_tags_parser().parse_args(rest)
            data = client.list_tags(prefix=args.prefix, limit=args.limit)
            if args.as_json:
                return 0, json.dumps(data, ensure_ascii=False, indent=2)
            lines = [
                f"{t.get('tag')}\t{t.get('count')} "
                f"(memories={t.get('memory_count')}, resources={t.get('resource_count')})"
                for t in data.get("tags", [])
            ]
            return 0, "\n".join(lines)

        return 2, f"Unknown command {cmd!r}. Expected: ls, tree, cat, grep, profile, tags."
    except BashShellError as exc:
        return 1, f"Error: {exc}"

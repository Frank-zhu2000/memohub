"""Pure-HTTP Git incremental ingest connector for MemoHub (zero core/DB imports)."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from memohub.connectors.http_client import ConnectorHttpError, MemoHubConnectorClient
from memohub.connectors.watch import (
    TEXT_MEDIA_TYPES,
    _normalize_uri_prefix,
    is_hard_excluded_path,
)
from memohub.exceptions import InvalidInputError
from memohub.models import ConnectorKind, Visibility

_GIT_TIMEOUT_S = 30.0
_COMMIT_LOG_FORMAT = "%x1e%H%x1f%an%x1f%aI%x1f%s%x1f%b%x1f"


@dataclass(slots=True)
class GitIngestConfig:
    """Configuration for the pure-HTTP Git incremental ingest connector."""

    repo_dir: Path
    space_id: str
    connector_name: str = ""
    subject_id: str | None = None
    visibility: Visibility = Visibility.PRIVATE
    uri_prefix: str = "mem://connectors/git"
    max_commits: int = 50
    include_files: bool = True
    max_file_bytes: int = 2 * 1024 * 1024
    tags: tuple[str, ...] = ("git",)

    def __post_init__(self) -> None:
        self.repo_dir = Path(self.repo_dir)
        self.uri_prefix = _normalize_uri_prefix(self.uri_prefix, "mem://connectors/git")
        self.tags = tuple(str(t) for t in self.tags if str(t).strip())
        if self.max_commits < 0:
            raise ValueError("max_commits must be non-negative")
        if self.max_file_bytes <= 0:
            raise ValueError("max_file_bytes must be positive")


@dataclass(slots=True)
class GitIngestReport:
    """Summary returned by `GitIngestConnector.sync_once()`."""

    connector_id: str
    head_sha: str = ""
    ingested_commits: int = 0
    skipped_commits: int = 0
    ingested_files: int = 0
    skipped_files: int = 0
    tombstoned_files: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _ParsedCommit:
    sha: str
    author: str
    author_date_iso: str
    subject: str
    body: str
    stat_summary: str


def _parse_git_log_output(raw_stdout: str) -> list[_ParsedCommit]:
    commits: list[_ParsedCommit] = []
    for chunk in raw_stdout.split("\x1e"):
        if not chunk:
            continue
        parts = chunk.split("\x1f", 5)
        if len(parts) < 5:
            continue
        sha = parts[0].strip()
        if not sha:
            continue
        author = parts[1].strip()
        author_date_iso = parts[2].strip()
        subject = parts[3].strip()
        body = parts[4].strip()
        stat_summary = parts[5].strip() if len(parts) > 5 else ""
        commits.append(
            _ParsedCommit(
                sha=sha,
                author=author,
                author_date_iso=author_date_iso,
                subject=subject,
                body=body,
                stat_summary=stat_summary,
            )
        )
    return commits


def _render_commit_markdown(commit: _ParsedCommit) -> str:
    lines = [
        f"# Commit {commit.sha[:12]}: {commit.subject}",
        "",
        f"- **SHA**: `{commit.sha}`",
        f"- **Author**: {commit.author}",
        f"- **Date**: {commit.author_date_iso}",
    ]
    if commit.body:
        lines.extend(["", "## Message", "", commit.body])
    if commit.stat_summary:
        lines.extend(["", "## Changed Files", "", "```text", commit.stat_summary, "```"])
    lines.append("")
    return "\n".join(lines)


def _parse_iso_datetime(raw: str) -> datetime | str | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return datetime.fromisoformat(cleaned)
    except ValueError:
        return cleaned


class GitIngestConnector:
    """Pure-HTTP Git commit & tracked-file incremental ingest connector."""

    def __init__(self, client: MemoHubConnectorClient, config: GitIngestConfig) -> None:
        self.client = client
        self.config = config
        self._connector_id: str | None = None

    async def _run_git(
        self, *args: str, cwd: Path | None = None
    ) -> tuple[int, str, str]:
        repo_path = str(cwd if cwd is not None else self.config.repo_dir)
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                repo_path,
                "-c",
                "core.quotepath=false",
                "-c",
                "i18n.logOutputEncoding=utf-8",
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise InvalidInputError("git executable not found on PATH") from exc

        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=_GIT_TIMEOUT_S,
            )
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise InvalidInputError(
                f"git command timed out after {_GIT_TIMEOUT_S:.0f}s: {' '.join(args[:3])}"
            ) from exc

        stdout = stdout_bytes.decode("utf-8", errors="replace")
        stderr = stderr_bytes.decode("utf-8", errors="replace")
        return int(proc.returncode or 0), stdout, stderr

    async def _verify_git_directory(self) -> Path:
        target = self.config.repo_dir
        if not target.exists() or not target.is_dir():
            raise InvalidInputError(f"Git repository directory does not exist: {target}")
        rc, stdout, stderr = await self._run_git("rev-parse", "--show-toplevel")
        if rc != 0 or not stdout.strip():
            detail = stderr.strip() or "not a git repository"
            raise InvalidInputError(f"Not a valid Git repository ({target}): {detail}")
        return target.resolve()

    def _effective_connector_name(self, target_resolved: Path) -> str:
        raw = self.config.connector_name.strip() or f"git:{target_resolved.name or 'repository'}"
        return raw[:128]

    async def _ensure_connector(self, target_resolved: Path) -> str:
        if self._connector_id is not None:
            return self._connector_id
        name = self._effective_connector_name(target_resolved)
        rec = await self.client.ensure_connector(
            self.config.space_id,
            kind=ConnectorKind.GIT,
            name=name,
            subject_id=self.config.subject_id,
            visibility=self.config.visibility,
            uri_path=f"{self.config.uri_prefix}/",
            config={
                "repo_name": target_resolved.name,
                "max_commits": self.config.max_commits,
                "include_files": self.config.include_files,
                "uri_prefix": self.config.uri_prefix,
            },
        )
        self._connector_id = str(rec["id"])
        return self._connector_id

    async def sync_once(self) -> GitIngestReport:
        """Ingest new commits and optional tracked files via HTTP; tombstone deleted files."""
        target_resolved = await self._verify_git_directory()
        connector_id = await self._ensure_connector(target_resolved)
        connector_name = self._effective_connector_name(target_resolved)

        head_rc, head_out, _head_err = await self._run_git(
            "rev-parse", "HEAD", cwd=target_resolved
        )
        head_sha = head_out.strip() if head_rc == 0 else ""
        report = GitIngestReport(connector_id=connector_id, head_sha=head_sha)

        active_cursors = await self.client.list_active_cursors(connector_id)
        active_by_ext: dict[str, dict[str, Any]] = {
            str(cur["external_id"]): cur
            for cur in active_cursors
            if cur.get("external_id")
        }

        # 1. Incremental commit summaries
        if head_sha and self.config.max_commits > 0:
            log_rc, log_out, log_err = await self._run_git(
                "log",
                "-n",
                str(self.config.max_commits),
                "--reverse",
                f"--format={_COMMIT_LOG_FORMAT}",
                "--stat",
                "HEAD",
                "--",
                cwd=target_resolved,
            )
            if log_rc != 0:
                report.errors.append(f"git log failed: {log_err.strip()}")
            else:
                for commit in _parse_git_log_output(log_out):
                    ext_id = f"commit:{commit.sha}"
                    if ext_id in active_by_ext:
                        report.skipped_commits += 1
                        continue
                    try:
                        commit_md = _render_commit_markdown(commit)
                        sha256 = hashlib.sha256(commit_md.encode("utf-8")).hexdigest()
                        uri_hint = f"{self.config.uri_prefix}/commits/{commit.sha[:12]}.md"[:512]
                        commit_dt = _parse_iso_datetime(commit.author_date_iso)
                        retain_resp = await self.client.retain_resource(
                            self.config.space_id,
                            content=commit_md,
                            subject_id=self.config.subject_id,
                            visibility=self.config.visibility,
                            title=f"{commit.sha[:12]} {commit.subject}"[:200],
                            uri_hint=uri_hint,
                            tags=self.config.tags,
                            media_type="text/markdown",
                            external_ref=f"git:{connector_name}:commit:{commit.sha}",
                            occurred_at=commit_dt,
                            metadata={
                                "connector_id": connector_id,
                                "connector_kind": ConnectorKind.GIT.value,
                                "commit_sha": commit.sha,
                                "author": commit.author,
                            },
                        )
                        await self.client.upsert_cursor(
                            connector_id,
                            external_id=ext_id,
                            external_etag=commit.sha,
                            content_sha256=sha256,
                            resource_id=retain_resp.get("resource_id"),
                            source_id=retain_resp.get("source_id"),
                            uri_path=uri_hint,
                            metadata={
                                "kind": "commit",
                                "sha": commit.sha,
                                "occurred_at": commit.author_date_iso,
                            },
                        )
                        report.ingested_commits += 1
                    except ConnectorHttpError as exc:
                        report.errors.append(f"commit:{commit.sha[:12]}: {exc}")

        # 2. Optional incremental tracked file sync + deletion tombstones
        if self.config.include_files:
            ls_rc, ls_out, ls_err = await self._run_git(
                "ls-files", "-z", "--", cwd=target_resolved
            )
            if ls_rc != 0:
                report.errors.append(f"git ls-files failed: {ls_err.strip()}")
                return report

            seen_file_ids: set[str] = set()
            tracked_paths = sorted(p for p in ls_out.split("\x00") if p)

            for rel_posix in tracked_paths:
                ext_id = f"file:{rel_posix}"
                if len(ext_id) > 512:
                    continue
                if is_hard_excluded_path(rel_posix):
                    continue
                fpath = target_resolved / rel_posix
                ext = fpath.suffix.lower()
                if ext not in TEXT_MEDIA_TYPES:
                    continue
                try:
                    resolved_file = fpath.resolve(strict=True)
                except OSError:
                    continue
                if not resolved_file.is_relative_to(target_resolved):
                    continue
                resolved_rel = resolved_file.relative_to(target_resolved).as_posix()
                if is_hard_excluded_path(resolved_rel) or not resolved_file.is_file():
                    continue
                seen_file_ids.add(ext_id)
                try:
                    stat = resolved_file.stat()
                except OSError as exc:
                    report.errors.append(f"{rel_posix}: stat failed ({exc})")
                    continue
                if stat.st_size == 0 or stat.st_size > self.config.max_file_bytes:
                    continue

                try:
                    raw = resolved_file.read_bytes()
                    if not raw or len(raw) > self.config.max_file_bytes:
                        continue
                    sha256 = hashlib.sha256(raw).hexdigest()
                    existing = active_by_ext.get(ext_id)
                    if existing is not None and existing.get("content_sha256") == sha256:
                        report.skipped_files += 1
                        continue

                    text = raw.decode("utf-8")
                    media_type = TEXT_MEDIA_TYPES[ext]
                    uri_hint = f"{self.config.uri_prefix}/files/{rel_posix}"[:512]
                    retain_resp = await self.client.retain_resource(
                        self.config.space_id,
                        content=text,
                        subject_id=self.config.subject_id,
                        visibility=self.config.visibility,
                        title=rel_posix,
                        uri_hint=uri_hint,
                        tags=self.config.tags,
                        media_type=media_type,
                        external_ref=f"git:{connector_name}:file:{rel_posix}",
                        metadata={
                            "connector_id": connector_id,
                            "connector_kind": ConnectorKind.GIT.value,
                            "relative_path": rel_posix,
                            "head_sha": head_sha,
                            "content_sha256": sha256,
                        },
                    )
                    await self.client.upsert_cursor(
                        connector_id,
                        external_id=ext_id,
                        external_etag=head_sha,
                        content_sha256=sha256,
                        resource_id=retain_resp.get("resource_id"),
                        source_id=retain_resp.get("source_id"),
                        uri_path=uri_hint,
                        metadata={
                            "kind": "file",
                            "relative_path": rel_posix,
                            "media_type": media_type,
                            "byte_size": len(raw),
                        },
                    )
                    report.ingested_files += 1
                except (OSError, UnicodeDecodeError, ConnectorHttpError) as exc:
                    report.errors.append(f"{rel_posix}: {exc}")

            deleted_file_ids = sorted(
                ext_id
                for ext_id in active_by_ext
                if ext_id.startswith("file:") and ext_id not in seen_file_ids
            )
            if deleted_file_ids:
                try:
                    tomb_resp = await self.client.tombstone(
                        connector_id,
                        deleted_file_ids,
                        reason="git_file_deleted",
                    )
                    report.tombstoned_files = int(
                        tomb_resp.get("tombstoned_cursors", len(deleted_file_ids))
                    )
                except ConnectorHttpError as exc:
                    report.errors.append(f"tombstone: {exc}")

        return report

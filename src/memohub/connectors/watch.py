"""Pure-HTTP local directory watch connector for MemoHub (zero core/DB imports)."""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from memohub.connectors.http_client import ConnectorHttpError, MemoHubConnectorClient
from memohub.exceptions import InvalidInputError
from memohub.models import ConnectorKind, Visibility

DEFAULT_EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
)

DEFAULT_EXCLUDED_FILE_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    ".env*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.db",
    "*.sqlite",
    "*.sqlite3",
    "*.pyc",
)

TEXT_MEDIA_TYPES: dict[str, str] = {
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".py": "text/x-python",
    ".ts": "text/typescript",
    ".tsx": "text/tsx",
    ".js": "text/javascript",
    ".jsx": "text/jsx",
    ".go": "text/x-go",
    ".rs": "text/x-rust",
    ".sql": "text/x-sql",
    ".json": "application/json",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
}

MEDIA_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
}


def _normalize_uri_prefix(raw: str, default: str) -> str:
    cleaned = (raw or "").strip().rstrip("/")
    if not cleaned:
        return default
    if not cleaned.lower().startswith("mem://"):
        cleaned = f"mem://{cleaned.lstrip('/')}"
    return cleaned


def is_hard_excluded_path(rel_posix: str) -> bool:
    """Return True if any path segment or basename matches hard secret/VCS/build exclusions."""
    parts = PurePosixPath(rel_posix).parts
    if not parts:
        return True
    for seg in parts[:-1]:
        if seg.lower() in DEFAULT_EXCLUDED_DIRS:
            return True
    name_l = parts[-1].lower()
    if name_l in DEFAULT_EXCLUDED_DIRS:
        return True
    return any(fnmatch.fnmatch(name_l, pat) for pat in DEFAULT_EXCLUDED_FILE_PATTERNS)


def _load_gitignore_patterns(root_resolved: Path) -> tuple[str, ...]:
    gitignore = root_resolved / ".gitignore"
    if not gitignore.exists():
        return ()
    try:
        resolved = gitignore.resolve(strict=True)
        if not resolved.is_relative_to(root_resolved) or not resolved.is_file():
            return ()
        text = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ()

    patterns: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        patterns.append(line)
    return tuple(patterns)


def _matches_ignore_pattern(rel_posix: str, pattern: str, *, is_dir: bool = False) -> bool:
    pat = pattern.strip()
    if not pat:
        return False
    if pat.startswith("**/"):
        sub_pat = pat[3:]
        if _matches_ignore_pattern(rel_posix, sub_pat, is_dir=is_dir):
            return True
    dir_only = pat.endswith("/")
    if dir_only:
        pat = pat.rstrip("/")
    anchored = pat.startswith("/")
    if anchored:
        pat = pat.lstrip("/")
    if not pat:
        return False

    parts = PurePosixPath(rel_posix).parts
    if dir_only:
        if anchored:
            return rel_posix == pat or rel_posix.startswith(f"{pat}/")
        if is_dir and (
            fnmatch.fnmatch(parts[-1], pat) or fnmatch.fnmatch(rel_posix, pat)
        ):
            return True
        if "/" in pat:
            return (
                rel_posix == pat
                or rel_posix.startswith(f"{pat}/")
                or fnmatch.fnmatch(rel_posix, f"{pat}/*")
                or fnmatch.fnmatch(rel_posix, f"*/{pat}/*")
            )
        check_segments = parts if is_dir else parts[:-1]
        return any(fnmatch.fnmatch(seg, pat) for seg in check_segments)

    if anchored:
        return fnmatch.fnmatch(rel_posix, pat) or rel_posix.startswith(f"{pat}/")
    if "/" in pat:
        return fnmatch.fnmatch(rel_posix, pat) or fnmatch.fnmatch(rel_posix, f"*/{pat}")
    return (
        fnmatch.fnmatch(parts[-1], pat)
        or fnmatch.fnmatch(rel_posix, pat)
        or any(fnmatch.fnmatch(seg, pat) for seg in parts)
    )


def _matches_any_pattern(
    rel_posix: str,
    patterns: tuple[str, ...],
    *,
    is_dir: bool = False,
) -> bool:
    return any(_matches_ignore_pattern(rel_posix, pat, is_dir=is_dir) for pat in patterns)


@dataclass(slots=True)
class WatchConfig:
    """Configuration for the pure-HTTP local directory watch connector."""

    root_dir: Path
    space_id: str
    connector_name: str = ""
    subject_id: str | None = None
    visibility: Visibility = Visibility.PRIVATE
    uri_prefix: str = "mem://connectors/watch"
    include_media: bool = False
    max_file_bytes: int = 5 * 1024 * 1024
    ignore_patterns: tuple[str, ...] = ()
    tags: tuple[str, ...] = ("watch",)

    def __post_init__(self) -> None:
        self.root_dir = Path(self.root_dir)
        self.uri_prefix = _normalize_uri_prefix(self.uri_prefix, "mem://connectors/watch")
        self.ignore_patterns = tuple(str(p) for p in self.ignore_patterns if str(p).strip())
        self.tags = tuple(str(t) for t in self.tags if str(t).strip())
        if self.max_file_bytes <= 0:
            raise ValueError("max_file_bytes must be positive")


@dataclass(slots=True)
class WatchSyncReport:
    """Summary returned by a single `DirectoryWatchConnector.sync_once()` cycle."""

    connector_id: str
    scanned_files: int = 0
    ingested_files: int = 0
    skipped_unchanged: int = 0
    tombstoned_files: int = 0
    errors: list[str] = field(default_factory=list)


class DirectoryWatchConnector:
    """Pure-HTTP local directory incremental sync connector with deletion tombstones."""

    def __init__(self, client: MemoHubConnectorClient, config: WatchConfig) -> None:
        self.client = client
        self.config = config
        self._connector_id: str | None = None

    def _resolve_root(self) -> Path:
        root = self.config.root_dir
        if not root.exists() or not root.is_dir():
            raise InvalidInputError(f"Watch root directory does not exist: {root}")
        return root.resolve()

    def _effective_connector_name(self, root_resolved: Path) -> str:
        raw = self.config.connector_name.strip() or f"watch:{root_resolved.name or 'root'}"
        return raw[:128]

    async def _ensure_connector(self, root_resolved: Path) -> str:
        if self._connector_id is not None:
            return self._connector_id
        name = self._effective_connector_name(root_resolved)
        rec = await self.client.ensure_connector(
            self.config.space_id,
            kind=ConnectorKind.WATCH,
            name=name,
            subject_id=self.config.subject_id,
            visibility=self.config.visibility,
            uri_path=f"{self.config.uri_prefix}/",
            config={
                "root_name": root_resolved.name,
                "include_media": self.config.include_media,
                "uri_prefix": self.config.uri_prefix,
            },
        )
        self._connector_id = str(rec["id"])
        return self._connector_id

    def _iter_eligible_files(
        self,
        root_resolved: Path,
        combined_ignores: tuple[str, ...],
    ) -> list[tuple[str, Path, bool, str]]:
        """Walk root_resolved deterministically without following escaping/secret symlinks."""
        discovered: list[tuple[str, Path, bool, str]] = []

        for current_root, dirnames, filenames in os.walk(
            root_resolved,
            topdown=True,
            followlinks=False,
        ):
            cur_path = Path(current_root)
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                if dname.lower() in DEFAULT_EXCLUDED_DIRS:
                    continue
                dpath = cur_path / dname
                if dpath.is_symlink():
                    continue
                rel_dir = dpath.relative_to(root_resolved).as_posix()
                if is_hard_excluded_path(rel_dir) or _matches_any_pattern(
                    rel_dir, combined_ignores, is_dir=True
                ):
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                fpath = cur_path / fname
                rel_posix = fpath.relative_to(root_resolved).as_posix()
                if len(rel_posix) > 512:
                    continue
                if is_hard_excluded_path(rel_posix) or _matches_any_pattern(
                    rel_posix, combined_ignores, is_dir=False
                ):
                    continue

                ext = fpath.suffix.lower()
                if ext in TEXT_MEDIA_TYPES:
                    is_media = False
                    media_type = TEXT_MEDIA_TYPES[ext]
                elif self.config.include_media and ext in MEDIA_TYPES:
                    is_media = True
                    media_type = MEDIA_TYPES[ext]
                else:
                    continue

                try:
                    resolved_file = fpath.resolve(strict=True)
                except OSError:
                    continue
                if not resolved_file.is_relative_to(root_resolved):
                    continue
                resolved_rel = resolved_file.relative_to(root_resolved).as_posix()
                if is_hard_excluded_path(resolved_rel) or _matches_any_pattern(
                    resolved_rel, combined_ignores, is_dir=False
                ):
                    continue
                if not resolved_file.is_file():
                    continue

                discovered.append((rel_posix, resolved_file, is_media, media_type))

        return discovered

    async def sync_once(self) -> WatchSyncReport:
        """Scan root_dir once, upsert changed/new files via HTTP, and tombstone deleted files."""
        root_resolved = self._resolve_root()
        connector_id = await self._ensure_connector(root_resolved)
        connector_name = self._effective_connector_name(root_resolved)
        report = WatchSyncReport(connector_id=connector_id)

        active_cursors = await self.client.list_active_cursors(connector_id)
        active_by_ext: dict[str, dict[str, Any]] = {
            str(cur["external_id"]): cur
            for cur in active_cursors
            if cur.get("external_id")
        }

        combined_ignores = (*_load_gitignore_patterns(root_resolved), *self.config.ignore_patterns)
        candidates = self._iter_eligible_files(root_resolved, combined_ignores)
        seen_external_ids: set[str] = set()

        for rel_posix, resolved_file, is_media, media_type in candidates:
            seen_external_ids.add(rel_posix)
            try:
                stat = resolved_file.stat()
            except OSError as exc:
                report.errors.append(f"{rel_posix}: stat failed ({exc})")
                continue
            if stat.st_size == 0 or stat.st_size > self.config.max_file_bytes:
                continue

            report.scanned_files += 1

            try:
                raw = resolved_file.read_bytes()
                if not raw or len(raw) > self.config.max_file_bytes:
                    continue
                sha256 = hashlib.sha256(raw).hexdigest()
                etag = f"{stat.st_mtime_ns}:{len(raw)}"

                existing = active_by_ext.get(rel_posix)
                if existing is not None and existing.get("content_sha256") == sha256:
                    report.skipped_unchanged += 1
                    continue

                uri_hint = f"{self.config.uri_prefix}/{rel_posix}"[:512]
                if is_media:
                    att_resp = await self.client.upload_attachment(
                        self.config.space_id,
                        filename=resolved_file.name,
                        content=raw,
                        media_type=media_type,
                        subject_id=self.config.subject_id,
                        visibility=self.config.visibility,
                        ingest_mode="rag_only",
                        parse_mode="auto",
                        tags=self.config.tags,
                        uri_hint=uri_hint,
                    )
                    att_obj = att_resp.get("attachment") or {}
                    await self.client.upsert_cursor(
                        connector_id,
                        external_id=rel_posix,
                        external_etag=etag,
                        content_sha256=sha256,
                        resource_id=att_obj.get("resource_id"),
                        attachment_id=att_obj.get("id"),
                        source_id=att_obj.get("source_id"),
                        uri_path=str(att_obj.get("uri_path") or uri_hint)[:512],
                        metadata={
                            "connector_kind": ConnectorKind.WATCH.value,
                            "media_type": media_type,
                            "byte_size": len(raw),
                        },
                    )
                else:
                    text = raw.decode("utf-8")
                    occurred_at = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
                    retain_resp = await self.client.retain_resource(
                        self.config.space_id,
                        content=text,
                        subject_id=self.config.subject_id,
                        visibility=self.config.visibility,
                        title=rel_posix,
                        uri_hint=uri_hint,
                        tags=self.config.tags,
                        media_type=media_type,
                        external_ref=f"watch:{connector_name}:{rel_posix}",
                        occurred_at=occurred_at,
                        metadata={
                            "connector_id": connector_id,
                            "connector_kind": ConnectorKind.WATCH.value,
                            "relative_path": rel_posix,
                            "content_sha256": sha256,
                        },
                    )
                    await self.client.upsert_cursor(
                        connector_id,
                        external_id=rel_posix,
                        external_etag=etag,
                        content_sha256=sha256,
                        resource_id=retain_resp.get("resource_id"),
                        source_id=retain_resp.get("source_id"),
                        uri_path=uri_hint,
                        metadata={
                            "connector_kind": ConnectorKind.WATCH.value,
                            "media_type": media_type,
                            "byte_size": len(raw),
                        },
                    )
                report.ingested_files += 1
            except (OSError, UnicodeDecodeError, ConnectorHttpError) as exc:
                report.errors.append(f"{rel_posix}: {exc}")

        deleted_ids = sorted(ext_id for ext_id in active_by_ext if ext_id not in seen_external_ids)
        if deleted_ids:
            try:
                tomb_resp = await self.client.tombstone(
                    connector_id,
                    deleted_ids,
                    reason="file_deleted",
                )
                report.tombstoned_files = int(
                    tomb_resp.get("tombstoned_cursors", len(deleted_ids))
                )
            except ConnectorHttpError as exc:
                report.errors.append(f"tombstone: {exc}")

        return report

    async def watch_loop(
        self,
        interval_s: float = 2.0,
        *,
        max_cycles: int | None = None,
        stop_event: asyncio.Event | None = None,
    ) -> list[WatchSyncReport]:
        """Continuously poll `sync_once()` until `max_cycles` is reached or `stop_event` is set."""
        if interval_s < 0:
            raise ValueError("interval_s must be non-negative")
        if max_cycles is not None and max_cycles < 0:
            raise ValueError("max_cycles must be non-negative")

        reports: list[WatchSyncReport] = []
        cycles = 0
        while max_cycles is None or cycles < max_cycles:
            if stop_event is not None and stop_event.is_set():
                break
            reports.append(await self.sync_once())
            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                break
            if stop_event is not None:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
                    break
                except TimeoutError:
                    continue
            else:
                await asyncio.sleep(interval_s)
        return reports

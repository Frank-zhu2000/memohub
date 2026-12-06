"""Pure-HTTP thin-shell external connectors for MemoHub (zero core/DB imports)."""

from __future__ import annotations

from memohub.connectors.git_ingest import (
    GitIngestConfig,
    GitIngestConnector,
    GitIngestReport,
)
from memohub.connectors.http_client import (
    ConnectorConnectionConfig,
    ConnectorHttpError,
    MemoHubConnectorClient,
)
from memohub.connectors.watch import (
    DEFAULT_EXCLUDED_DIRS,
    DEFAULT_EXCLUDED_FILE_PATTERNS,
    MEDIA_TYPES,
    TEXT_MEDIA_TYPES,
    DirectoryWatchConnector,
    WatchConfig,
    WatchSyncReport,
    is_hard_excluded_path,
)

__all__: list[str] = [
    "ConnectorConnectionConfig",
    "ConnectorHttpError",
    "DEFAULT_EXCLUDED_DIRS",
    "DEFAULT_EXCLUDED_FILE_PATTERNS",
    "DirectoryWatchConnector",
    "GitIngestConfig",
    "GitIngestConnector",
    "GitIngestReport",
    "MEDIA_TYPES",
    "MemoHubConnectorClient",
    "TEXT_MEDIA_TYPES",
    "WatchConfig",
    "WatchSyncReport",
    "is_hard_excluded_path",
]

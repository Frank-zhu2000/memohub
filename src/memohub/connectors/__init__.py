"""Pure-HTTP thin-shell external connectors for MemoHub (zero core/DB imports)."""

from __future__ import annotations

from memohub.connectors.feishu_sync import (
    FeishuSyncConfig,
    FeishuSyncConnector,
    FeishuSyncReport,
)
from memohub.connectors.git_ingest import (
    GitIngestConfig,
    GitIngestConnector,
    GitIngestReport,
)
from memohub.connectors.github_sync import (
    GITHUB_DOC_MEDIA_TYPES,
    MAX_UPSTREAM_RESPONSE_BYTES,
    GitHubSyncConfig,
    GitHubSyncConnector,
    GitHubSyncReport,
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
    "FeishuSyncConfig",
    "FeishuSyncConnector",
    "FeishuSyncReport",
    "GITHUB_DOC_MEDIA_TYPES",
    "GitHubSyncConfig",
    "GitHubSyncConnector",
    "GitHubSyncReport",
    "GitIngestConfig",
    "GitIngestConnector",
    "GitIngestReport",
    "MAX_UPSTREAM_RESPONSE_BYTES",
    "MEDIA_TYPES",
    "MemoHubConnectorClient",
    "TEXT_MEDIA_TYPES",
    "WatchConfig",
    "WatchSyncReport",
    "is_hard_excluded_path",
]

"""Domain exceptions for MemoHub Core."""


class MemoHubError(Exception):
    """Base exception for all MemoHub domain failures."""


class ConfigurationError(MemoHubError):
    """Raised when required cloud LLM or Embedding settings are missing or invalid."""


class WriteBlockedError(MemoHubError):
    """Raised when WriteGuard blocks high-confidence malicious input (e.g. prompt injection)."""

    def __init__(self, message: str, matched_rules: list[str] | None = None) -> None:
        super().__init__(message)
        self.matched_rules: list[str] = list(matched_rules or [])


class EmbeddingDimensionError(MemoHubError):
    """Raised when an embedding vector dimension does not match configured embedding_dim."""


class InvalidInputError(MemoHubError, ValueError):
    """Raised when client-supplied input (URI, subject path, or Markdown) is invalid."""

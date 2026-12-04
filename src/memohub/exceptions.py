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


class ConflictError(MemoHubError):
    """Raised when an optimistic-locking (CAS) version check fails."""

    def __init__(
        self,
        message: str,
        expected_version: int | None = None,
        actual_version: int | None = None,
    ) -> None:
        super().__init__(message)
        self.expected_version: int | None = expected_version
        self.actual_version: int | None = actual_version


class SignatureVerificationError(MemoHubError):
    """Raised when an incoming webhook HMAC signature is missing or invalid."""


class ArchiveIntegrityError(MemoHubError):
    """Raised when cold-archived ciphertext or unwrapped DEK fails cryptographic verification."""


class CryptoShreddedError(MemoHubError):
    """Raised when attempting to unwrap or decrypt content whose subject DEK was destroyed."""

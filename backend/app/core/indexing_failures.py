"""Internal indexing failures and bounded local recovery policy."""

import httpx
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from sqlalchemy.exc import OperationalError, TimeoutError as DatabaseTimeout

from app.core.failures import Failure, OperationFailure, classify_failure


# Includes the legacy generic code so already interrupted jobs remain recoverable.
RECOVERABLE_INDEX_CODES = frozenset({
    "INDEXING_FAILED", "VECTOR_STORE_UNAVAILABLE", "INDEX_VERIFICATION_FAILED",
    "INDEX_UPSERT_FAILED", "INDEX_PUBLICATION_FAILED", "INDEX_PUBLICATION_CONFLICT",
    "INDEX_SOURCE_CHANGED", "INDEX_COMPLETION_INTERRUPTED",
})


class IndexingFailure(OperationFailure):
    """Carries internal diagnostics without extending the public response schema."""

    def __init__(self, failure, chunks):
        super().__init__(failure)
        self.chunks = chunks


def classify_index_failure(exc, stage, code="INDEXING_FAILED", *, message="Evidence index processing failed."):
    original = classify_failure(exc, Failure(
        code, "indexing", stage, message, retryable=False,
    ))
    if isinstance(getattr(exc, "failure", None), Failure):
        return original
    cause = exc
    # Qdrant's HTTP adapter wraps transport errors in .source.
    for _ in range(8):
        if not isinstance(cause, ResponseHandlingException):
            break
        cause = cause.source
    retryable = isinstance(cause, (
        httpx.NetworkError, httpx.TimeoutException, ConnectionError, TimeoutError,
        OperationalError, DatabaseTimeout,
    ))
    if isinstance(cause, UnexpectedResponse):
        retryable = cause.status_code == 429 or (
            cause.status_code is not None and 500 <= cause.status_code < 600
        )
    return Failure(code, "indexing", stage, original.public_message, retryable=retryable)

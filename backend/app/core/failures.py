"""Safe failure facts shared by HTTP, worker and streaming boundaries."""
from dataclasses import dataclass, replace

from fastapi import HTTPException


@dataclass(frozen=True, slots=True)
class Failure:
    code: str
    subsystem: str
    stage: str
    public_message: str
    status: int | None = None
    dispatch: str | None = None
    response_received: bool | None = None
    outcome: str | None = None
    retryable: bool | None = None
    reconciliation: bool | None = None
    operation: str | None = None
    slot: str | None = None
    provider: str | None = None
    provider_operation_id: str | None = None
    provider_status: int | None = None


class OperationalHTTPError(HTTPException):
    def __init__(self, status, message, *, code, subsystem, stage, headers=None,
                 dispatch=None, response_received=None, outcome=None, retryable=None):
        super().__init__(status, message, headers=headers)
        self.failure = Failure(code, subsystem, stage, message, status, dispatch,
                               response_received, outcome, retryable)


class OperationFailure(RuntimeError):
    """An originating operation failed with a known, safe classification."""

    def __init__(self, failure: Failure):
        super().__init__(failure.public_message)
        self.failure = failure


_HTTP_FAILURES = {
    400: ("INVALID_REQUEST", "Check the request and try again."),
    401: ("AUTH_REQUIRED", "Sign in to continue."),
    403: ("ACCESS_DENIED", "This operation is not available."),
    404: ("RESOURCE_NOT_FOUND", "Resource not found."),
    409: ("OPERATION_CONFLICT", "The operation conflicts with the current state."),
    413: ("INPUT_BUDGET_EXCEEDED", "The request exceeds the allowed size."),
    422: ("INVALID_REQUEST", "Check the request and try again."),
    429: ("RATE_LIMITED", "Request limit reached. Try again later."),
    503: ("DEPENDENCY_UNAVAILABLE", "A required service is temporarily unavailable."),
}


def classify_failure(exc: Exception, fallback: Failure) -> Failure:
    failure = getattr(exc, "failure", None)
    if isinstance(failure, Failure):
        return failure
    if isinstance(exc, HTTPException):
        code, message = _HTTP_FAILURES.get(exc.status_code, (fallback.code, fallback.public_message))
        return replace(fallback, code=code, public_message=message, status=exc.status_code)
    return fallback

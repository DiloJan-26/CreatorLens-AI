"""HTTP and SSE adapters for the existing public error shapes."""
import logging
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from typing import get_args
from uuid import uuid4
from starlette.responses import JSONResponse

from app.core.failures import Failure, classify_failure
from app.core.logging import diagnostic_reference, diagnostic_scope, report_failure

logger = logging.getLogger(__name__)


class RequestDiagnostics:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        with diagnostic_scope(request_id=uuid4().hex):
            started = False

            async def track_start(message):
                nonlocal started
                if message["type"] == "http.response.start":
                    started = True
                await send(message)

            try:
                return await self.app(scope, receive, track_start)
            except Exception as exc:
                if started:
                    # The protocol boundary has already sent headers. Let the server
                    # terminate delivery; an HTTP error here would corrupt the stream.
                    raise
                failure = classify_failure(exc, Failure(
                    "INTERNAL_ERROR", "api", "request", "The request could not be completed.", 500))
                report_failure(logger, "api.request_failed", failure, exc)
                response = JSONResponse({"detail": failure.public_message, **error_fields(failure.code)},
                                        status_code=failure.status or 500,
                                        headers={"Cache-Control": "private, no-store"})
                return await response(scope, receive, track_start)


def error_fields(code):
    reference = diagnostic_reference()
    return {"code": code, **({"reference": reference} if reference else {})}


def http_error(exc: HTTPException, *, private=False):
    failure = classify_failure(exc, Failure("HTTP_ERROR", "api", "request", "Request failed."))
    headers = dict(exc.headers or {})
    if private:
        headers["Cache-Control"] = "private, no-store"
    return JSONResponse({"detail": exc.detail, **error_fields(failure.code)},
                        status_code=exc.status_code, headers=headers)


_MESSAGES = {
    "missing": "Field is required.",
    "json_invalid": "Invalid JSON.",
    "string_too_short": "Text is too short.",
    "string_too_long": "Text is too long.",
    "int_parsing": "Enter an integer.",
    "float_parsing": "Enter a number.",
    "bool_parsing": "Enter a boolean.",
    "extra_forbidden": "Unexpected field.",
}


def _declared_locations(request):
    allowed = {"body", "query", "path", "header", "cookie"}
    dependant = getattr(request.scope.get("route"), "dependant", None)
    if dependant is None:
        return allowed
    fields = [field for group in ("body_params", "query_params", "path_params", "header_params", "cookie_params")
              for field in getattr(dependant, group)]
    allowed.update(field.alias for field in fields)
    pending = [field.field_info.annotation for field in fields]
    seen = set()
    while pending:
        annotation = pending.pop()
        if id(annotation) in seen:
            continue
        seen.add(id(annotation))
        pending.extend(get_args(annotation))
        for name, field in getattr(annotation, "model_fields", {}).items():
            allowed.add(name)
            if field.alias:
                allowed.add(field.alias)
            pending.append(field.annotation)
    return allowed


async def validation_error(request, exc: RequestValidationError):
    allowed = _declared_locations(request)
    errors = []
    for error in exc.errors():
        field_type = error["type"]
        locations = [part if isinstance(part, int) or part in allowed else "field" for part in error["loc"]]
        errors.append({"loc": locations, "msg": _MESSAGES.get(field_type, "Invalid value."),
                       "type": field_type if field_type in _MESSAGES else "value_error"})
    return JSONResponse({"detail": errors, **error_fields("INVALID_REQUEST")}, status_code=422)


def stream_error(failure, *, headers=None):
    payload = {"message": failure.public_message, **error_fields(failure.code)}
    if failure.status is not None:
        payload["status"] = failure.status
    if headers and headers.get("Retry-After"):
        payload["retry_after"] = headers["Retry-After"]
    return payload

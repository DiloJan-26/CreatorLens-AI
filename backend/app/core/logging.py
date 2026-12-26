import json
import logging
import re
import traceback
from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from app.core.config import Settings, get_settings
from app.core.failures import Failure


_SENSITIVE_QUERY_PARAMETER = re.compile(
    r"(?i)([?&](?:api[_-]?key|key|token|access[_-]?token|password|secret)=)"
    r"([^&\s\"']+)"
)
_CREDENTIAL_URL = re.compile(
    r"(?i)\b((?:https?|redis(?:s)?|postgres(?:ql)?(?:\+[a-z0-9]+)?)://)"
    r"([^/@\s]+)@"
)
_AUTHORIZATION_VALUE = re.compile(
    r"""(?i)\b(authorization["']?\s*[:=]\s*["']?(?:bearer|basic)\s+)([^\s,;"']+)"""
)
_API_KEY_HEADER_VALUE = re.compile(
    r"""(?i)\b((?:x-goog-api-key|x-api-key|apikey)["']?\s*[:=]\s*["']?)([^\s,;"']+)"""
)


_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_FIELDS = frozenset({
    "request_id", "project_id", "job_id", "reservation_id", "task_id", "outbox_id",
    "provider_operation_id", "retrieval_run_id", "llm_run_id", "chat_session_id",
    "slot", "platform", "provider", "operation", "attempt", "duration_ms",
    "provider_status", "response_received", "dispatch", "outcome", "cost_status",
    "execution_phase", "expected_execution_phase", "execution_generation", "provider_exposure",
    "recovery_eligible", "recovery_decision", "settlement_outcome",
    "maintenance_id", "maintenance_trigger", "maintenance_decision", "maintenance_reason",
    "maintenance_credits_released", "abandoned_lease",
    "operator_id", "operator_audit_id", "publication_id",
    "cache_outcome", "cache_candidates_rejected", "older_cache_selected", "provider_requests_avoided",
})
_MAINTENANCE_SUMMARY_FIELDS = frozenset({
    "status", "jobs_examined", "jobs_closed", "indexing_recovered", "providers_reconciled",
    "reservations_resolved", "credits_released", "outbox_attempts", "outbox_acknowledged",
    "deferred", "failures", "additional_work", "elapsed_ms",
})
_context = ContextVar("diagnostic_context", default={})


@contextmanager
def diagnostic_scope(**fields):
    token = _context.set({**_context.get(), **fields})
    try:
        yield
    finally:
        _context.reset(token)


def bind_diagnostics(**fields):
    current = _context.get()
    if current:
        _context.set({**current, **fields})


def diagnostic_reference():
    return _context.get().get("request_id")


def _exception_locations(exc):
    chain = []
    seen = set()
    while exc is not None and id(exc) not in seen and len(chain) < 4:
        seen.add(id(exc))
        frames = traceback.extract_tb(exc.__traceback__, limit=-8)
        chain.append({"exception_type": type(exc).__name__, "stack": [
            f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}" for frame in frames
        ]})
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return chain


def report_failure(logger, event, failure: Failure, exc=None, *, level=logging.ERROR, **fields):
    # A failing handler or formatter must not mask the application exception.
    try:
        logger.log(level, event, extra={"diagnostic_event": event, "failure": failure,
                   "diagnostic_fields": fields, "diagnostic_exceptions": _exception_locations(exc)})
    except Exception:
        pass


def redact_sensitive_text(text: str, *, secret_values: Iterable[str] = ()) -> str:
    """Remove configured credentials and common credential URL shapes from logs."""
    redacted = text
    for secret in secret_values:
        if secret:
            redacted = redacted.replace(secret, "[redacted]")

    redacted = _SENSITIVE_QUERY_PARAMETER.sub(r"\1[redacted]", redacted)
    redacted = _CREDENTIAL_URL.sub(r"\1[redacted]@", redacted)
    redacted = _AUTHORIZATION_VALUE.sub(r"\1[redacted]", redacted)
    redacted = _JWT.sub('[redacted-jwt]', redacted)
    return _API_KEY_HEADER_VALUE.sub(r"\1[redacted]", redacted)


class SecretRedactionFilter(logging.Filter):
    """Sanitize each formatted log message before a handler emits it."""

    def __init__(self, secret_values: Iterable[str] = ()) -> None:
        super().__init__()
        self._secret_values = tuple(value for value in secret_values if value)

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_sensitive_text(
            record.getMessage(),
            secret_values=self._secret_values,
        )
        record.args = ()
        return True


class SafeEventFormatter(logging.Formatter):
    """Render allowlisted diagnostics and stack locations through one redaction pass."""

    def __init__(self, role, secret_values):
        super().__init__()
        self.role = role
        self.secret_values = secret_values

    def format(self, record):
        event = getattr(record, "diagnostic_event", None)
        failure = getattr(record, "failure", None)
        context = {**_context.get(), **getattr(record, "diagnostic_fields", {})}
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "severity": record.levelname,
            "role": self.role,
            "logger": record.name,
            "event": event or "log_message",
            **{key: value for key, value in context.items() if key in _FIELDS
               and isinstance(value, (str, int, bool))},
        }
        summary = context.get("maintenance_summary")
        if event == "maintenance.pass_finished" and isinstance(summary, dict):
            payload["maintenance_summary"] = {
                key: value for key, value in summary.items()
                if key in _MAINTENANCE_SUMMARY_FIELDS and isinstance(value, (int, str))
            }
        readback = context.get("vector_readback")
        if event == "indexing.failed" and isinstance(readback, dict):
            payload["vector_readback"] = readback
        if isinstance(failure, Failure):
            payload.update({key: value for key, value in asdict(failure).items()
                            if value is not None and key != "public_message"})
            payload["description"] = failure.public_message
        elif record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
            payload.update(event="http.access", method=record.args[1], http_status=record.args[4])
        elif not record.exc_info:
            payload["message"] = record.getMessage()[:1000]
        exceptions = getattr(record, "diagnostic_exceptions", None)
        if record.exc_info:
            exceptions = _exception_locations(record.exc_info[1])
        if exceptions:
            payload["exceptions"] = exceptions
        # Apply regexes to individual strings before JSON escaping, then emit valid JSON.
        def sanitize(value):
            if isinstance(value, str):
                return redact_sensitive_text(value, secret_values=self.secret_values)
            if isinstance(value, dict):
                return {key: sanitize(item) for key, item in value.items()}
            if isinstance(value, list):
                return [sanitize(item) for item in value]
            return value
        return json.dumps(sanitize(payload), ensure_ascii=True)


def configure_service_logging(role, *loggers):
    secrets = _configured_secret_values(get_settings())
    for logger in loggers:
        for handler in logger.handlers:
            if not isinstance(handler.formatter, SafeEventFormatter):
                handler.setFormatter(SafeEventFormatter(role, secrets))
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def configure_secret_safe_worker_logging(logger):
    configure_service_logging("worker", logger)


def configure_web_logging():
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler()
        root.addHandler(handler)
        root.setLevel(logging.INFO)
    configure_service_logging("web", root, logging.getLogger("uvicorn"),
                              logging.getLogger("uvicorn.error"), logging.getLogger("uvicorn.access"))


def _configured_secret_values(settings: Settings) -> tuple[str, ...]:
    values = (
        settings.database_url,
        settings.test_database_url,
        settings.redis_url,
        settings.celery_broker_url_override,
        settings.celery_result_backend_override,
        settings.gemini_api_key,
        settings.qdrant_api_key,
        settings.youtube_api_key,
        settings.supadata_api_key,
        settings.apify_api_token,
        settings.deepgram_api_key,
        settings.langsmith_api_key,
        settings.engineering_access_key.get_secret_value() if settings.engineering_access_key else None,
        settings.operator_preview_key.get_secret_value() if getattr(settings, "operator_preview_key", None) else None,
    )
    return tuple(value for value in values if value)

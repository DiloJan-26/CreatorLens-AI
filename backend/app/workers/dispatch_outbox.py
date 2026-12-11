"""Reserve one durable broker attempt at a time, then publish outside SQL."""

from dataclasses import dataclass
from datetime import timedelta
import logging

from kombu.exceptions import EncodeError
from sqlalchemy import or_, select

from app.core.config import get_settings, setting_value
from app.core.failures import Failure
from app.core.logging import report_failure
from app.db.models.account import AppUser, DispatchOutbox
from app.db.session import database_session
from app.schemas.ingestion import IngestionJobStatus as Status, TERMINAL_JOB_STATUSES
from app.services.execution_authority import (
    DISPATCHABLE_OUTBOX_STATES, ExecutionClaim, ExecutionRejected, _utc, database_now, end_execution,
    lock_execution_project, lock_job_scope,
)


logger = logging.getLogger(__name__)
TASK_NAMES = {"extraction": "creatorlens.ingest_project", "index": "creatorlens.index_project"}
OUTBOX_BACKOFF_CAP_SECONDS = 30


@dataclass(frozen=True, slots=True)
class PublicationAttempt:
    claim: ExecutionClaim
    number: int


def close_outbox(outbox, state="closed"):
    outbox.state = state
    outbox.next_attempt_at = None


def _log(event, code, claim, *, attempt=None, exc=None, level=logging.INFO, dispatch=None):
    report_failure(
        logger, event, Failure(code, "outbox", "broker_publish", "Durable outbox publication.", dispatch=dispatch),
        exc, level=level, outbox_id=claim.outbox_id, task_id=claim.outbox_id, job_id=claim.job_id,
        reservation_id=claim.reservation_id, project_id=claim.project_id,
        execution_generation=claim.generation, attempt=attempt,
    )


def _delivery(session, identifier, attempt=None):
    phase = "index" if identifier.startswith("index:") else "extraction"
    job_id = identifier.removeprefix("index:") if phase == "index" else identifier
    job, reservation = lock_job_scope(session, job_id)
    outbox = session.get(DispatchOutbox, identifier, populate_existing=True, with_for_update=True)
    if outbox is None or outbox.state not in DISPATCHABLE_OUTBOX_STATES:
        return None
    if attempt is not None and (
        job is None or job.execution_generation != attempt.claim.generation
        or outbox.state != "publishing" or outbox.attempts != attempt.number
        or outbox.reservation_id != attempt.claim.reservation_id
    ):
        return None
    if job is None or reservation is None or outbox.reservation_id != reservation.id:
        close_outbox(outbox)
        report_failure(
            logger, "outbox.invalid_identity", Failure(
                "DISPATCH_IDENTITY_INVALID", "outbox", "attempt_admission",
                "Dispatch identity does not match authorized work.", dispatch="not_sent",
            ), level=logging.WARNING, outbox_id=identifier, reservation_id=outbox.reservation_id,
        )
        return None
    claim = ExecutionClaim(job.id, job.project_id, reservation.id, reservation.user_id, phase,
                           job.execution_generation, job.extraction_generation if phase == "index" else None)
    try:
        lock_execution_project(session, claim, "dispatch_admission")
    except ExecutionRejected:
        close_outbox(outbox)
        return None
    user = session.get(AppUser, reservation.user_id, populate_existing=True)
    expected = (
        job.status == Status.CHUNKING and job.lease_expires_at is None and job.execution_generation > 0
        if phase == "index"
        else job.status == Status.PENDING and job.execution_generation == 0
    )
    if job.status in TERMINAL_JOB_STATUSES or not expected:
        close_outbox(outbox)
        return None
    if (outbox.argument, outbox.task_name) != (job.id, TASK_NAMES[phase]):
        _end_delivery(session, job, outbox, claim, "DISPATCH_IDENTITY_INVALID")
        return None
    if not user or user.status != "active" or reservation.state not in (
        {"processing"} if phase == "index" else {"reserved", "processing"}
    ):
        _end_delivery(session, job, outbox, claim, "DISPATCH_NOT_AUTHORIZED")
        return None
    if job.execution_deadline_at is None:
        _end_delivery(session, job, outbox, claim, "LEGACY_EXECUTION_UNVERIFIED")
        return None
    deadline = _utc(job.execution_deadline_at)
    if phase == "extraction":
        if job.lease_expires_at is None:
            _end_delivery(session, job, outbox, claim, "EXECUTION_LEASE_UNVERIFIED")
            return None
        deadline = min(deadline, _utc(job.lease_expires_at))
    now = database_now(session)
    if now >= deadline:
        code = "EXECUTION_EXPIRED" if deadline == _utc(job.execution_deadline_at) else "QUEUE_EXPIRED"
        _end_delivery(session, job, outbox, claim, code)
        return None
    return job, outbox, claim, deadline, now


def _end_delivery(session, job, outbox, claim, code):
    end_execution(session, job, claim, code)
    close_outbox(outbox, "exhausted" if code == "DISPATCH_ATTEMPTS_EXHAUSTED" else "closed")
    _log("outbox.dispatch_closed", code, claim, attempt=outbox.attempts, level=logging.WARNING)


def _reserve_attempt(identifier, settings):
    with database_session() as session:
        delivery = _delivery(session, identifier)
        if delivery is None:
            return None
        job, outbox, claim, deadline, now = delivery
        if outbox.next_attempt_at is not None and now < _utc(outbox.next_attempt_at):
            _log("outbox.retry_deferred", "DISPATCH_BACKOFF", claim, attempt=outbox.attempts, level=logging.DEBUG)
            return None
        if outbox.attempts >= setting_value(settings, "outbox_max_attempts"):
            _end_delivery(session, job, outbox, claim, "DISPATCH_ATTEMPTS_EXHAUSTED")
            return None
        if outbox.state == "publishing":
            _log("outbox.attempt_expired", "DISPATCH_UNCONFIRMED", claim,
                 attempt=outbox.attempts, dispatch="unknown", level=logging.WARNING)
        outbox.attempts += 1
        outbox.state = "publishing"
        seconds = max(15, 3 * setting_value(settings, "celery_broker_connection_timeout_seconds"))
        outbox.next_attempt_at = min(deadline, now + timedelta(seconds=seconds))
        return PublicationAttempt(claim, outbox.attempts)


def _record_attempt(attempt, outcome, settings):
    with database_session() as session:
        delivery = _delivery(session, attempt.claim.outbox_id, attempt)
        if delivery is None:
            return
        job, outbox, claim, deadline, now = delivery
        if claim != attempt.claim:
            return
        if outcome == "pending" and attempt.number >= setting_value(settings, "outbox_max_attempts"):
            _end_delivery(session, job, outbox, claim, "DISPATCH_ATTEMPTS_EXHAUSTED")
            return
        outbox.state = outcome
        delay = min(OUTBOX_BACKOFF_CAP_SECONDS,
                    setting_value(settings, "outbox_retry_base_seconds") * 2 ** (attempt.number - 1))
        if outcome == "sent":
            # Acknowledged work can still be waiting in the broker.
            delay = OUTBOX_BACKOFF_CAP_SECONDS
            if attempt.number >= setting_value(settings, "outbox_max_attempts"):
                outbox.next_attempt_at = deadline
                return
        outbox.next_attempt_at = min(deadline, now + timedelta(seconds=delay))


def dispatch(only_id=None, limit=None):
    """Publish up to the configured batch limit of due outbox records."""
    from app.workers.celery_app import celery_app
    from app.services.usage_reconciliation import mark_uncertain_operations

    settings = get_settings()
    limit = min(setting_value(settings, "outbox_batch_size"),
                max(1, limit) if limit is not None else setting_value(settings, "outbox_batch_size"))
    # Retain the existing provider review hook in its separate SQL transaction.
    with database_session() as session:
        mark_uncertain_operations(session)
    with database_session() as session:
        query = select(DispatchOutbox.id).where(
            DispatchOutbox.state.in_(DISPATCHABLE_OUTBOX_STATES),
            or_(DispatchOutbox.next_attempt_at.is_(None), DispatchOutbox.next_attempt_at <= database_now(session)),
        )
        if only_id is not None:
            query = query.where(DispatchOutbox.id == only_id)
        identifiers = session.scalars(query.order_by(DispatchOutbox.created_at, DispatchOutbox.id).limit(limit)).all()

    sent = 0
    for identifier in identifiers:
        attempt = _reserve_attempt(identifier, settings)
        if attempt is None:
            continue
        claim = attempt.claim
        _log("outbox.attempt_reserved", "DISPATCH_ATTEMPT_RESERVED", claim, attempt=attempt.number)
        try:
            celery_app.send_task(TASK_NAMES[claim.phase], args=[claim.job_id], task_id=identifier, retry=False)
        except EncodeError as exc:
            outcome = "pending"
            _log("outbox.publication_failed", "DISPATCH_NOT_SENT", claim,
                 attempt=attempt.number, exc=exc, dispatch="not_sent", level=logging.WARNING)
        except Exception as exc:
            outcome = "uncertain"
            _log("outbox.publication_unconfirmed", "DISPATCH_UNCONFIRMED", claim,
                 attempt=attempt.number, exc=exc, dispatch="unknown", level=logging.WARNING)
        else:
            outcome = "sent"
            sent += 1
        try:
            _record_attempt(attempt, outcome, settings)
        except Exception as exc:
            _log("outbox.result_write_failed", "DISPATCH_RESULT_WRITE_FAILED", claim,
                 attempt=attempt.number, exc=exc, dispatch="unknown", level=logging.ERROR)
    return sent


if __name__ == "__main__":
    print("Published outbox messages:", dispatch())

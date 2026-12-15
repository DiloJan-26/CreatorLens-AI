"""Reserve one durable broker attempt at a time, then publish outside SQL."""

from dataclasses import dataclass
from datetime import timedelta
import logging

from kombu.exceptions import EncodeError
from sqlalchemy import or_, select

from app.core.config import get_settings, setting_value
from app.core.failures import Failure
from app.core.logging import report_failure
from app.db.models.account import AnalysisReservation, AppUser, DispatchOutbox
from app.db.models.ingestion_job import IngestionJob
from app.db.session import database_session
from app.schemas.ingestion import IngestionJobStatus as Status, TERMINAL_JOB_STATUSES
from app.services.execution_authority import (
    DISPATCHABLE_OUTBOX_STATES, ExecutionClaim, ExecutionRejected, _utc, database_now, end_execution,
    lock_execution_project, lock_job_scope,
)


logger = logging.getLogger(__name__)
TASK_NAMES = {"extraction": "creatorlens.ingest_project", "index": "creatorlens.index_project"}
OUTBOX_BACKOFF_CAP_SECONDS = 30
MAINTENANCE_DELIVERY_HEADER = "creatorlens_maintenance"


@dataclass(frozen=True, slots=True)
class PublicationAttempt:
    claim: ExecutionClaim
    number: int


@dataclass(frozen=True, slots=True)
class DispatchResult:
    attempts: int = 0
    acknowledged: int = 0
    failures: int = 0
    broker_unavailable: bool = False
    deferred: bool = False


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


def _delivery(session, identifier, attempt=None, *, owner_user_id=None):
    phase = "index" if identifier.startswith("index:") else "extraction"
    job_id = identifier.removeprefix("index:") if phase == "index" else identifier
    job, reservation = lock_job_scope(session, job_id, owner_user_id=owner_user_id)
    outbox = session.get(DispatchOutbox, identifier, populate_existing=True, with_for_update=True)
    if outbox is None or outbox.state not in DISPATCHABLE_OUTBOX_STATES:
        return None
    if owner_user_id is not None:
        actual = session.get(AnalysisReservation, outbox.reservation_id, populate_existing=True)
        if job is None or actual is None or actual.user_id != owner_user_id:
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


def _reserve_attempt(identifier, settings, *, owner_user_id=None):
    with database_session() as session:
        delivery = _delivery(session, identifier, owner_user_id=owner_user_id)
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


def _due(now):
    return (DispatchOutbox.state.in_(DISPATCHABLE_OUTBOX_STATES),
            or_(DispatchOutbox.next_attempt_at.is_(None), DispatchOutbox.next_attempt_at <= now))


def outbox_candidates(session, *, owner_user_id=None, after=None, limit):
    now = database_now(session)
    job = IngestionJob
    query = select(DispatchOutbox.id, AnalysisReservation.user_id, DispatchOutbox.reservation_id).join(
        AnalysisReservation, AnalysisReservation.id == DispatchOutbox.reservation_id,
    ).join(job, (job.id == AnalysisReservation.job_id) & (job.project_id == AnalysisReservation.project_id)).where(
        *_due(now), DispatchOutbox.task_name.in_(tuple(TASK_NAMES.values())),
        or_(job.status.in_(TERMINAL_JOB_STATUSES),
            (job.execution_deadline_at > now) & or_(
                (job.status == Status.PENDING) & (job.lease_expires_at > now),
                (job.status == Status.CHUNKING) & job.lease_expires_at.is_(None),
            )),
    )
    if owner_user_id is not None:
        query = query.where(AnalysisReservation.user_id == owner_user_id)
    if after is not None:
        query = query.where(DispatchOutbox.id > after)
    return session.execute(query.order_by(DispatchOutbox.id).limit(limit)).all()


def publish_outbox_item(identifier, settings, *, owner_user_id=None, before_send=None):
    """Publish a reserved attempt outside SQL, with an optional maintenance fence."""
    from celery import current_task
    from app.workers.celery_app import celery_app

    attempt = _reserve_attempt(identifier, settings, owner_user_id=owner_user_id)
    if attempt is None:
        return DispatchResult(deferred=True)
    claim = attempt.claim
    _log("outbox.attempt_reserved", "DISPATCH_ATTEMPT_RESERVED", claim, attempt=attempt.number)
    if before_send is not None and not before_send():
        # The durable attempt lease handles recovery if our authority is gone.
        return DispatchResult(deferred=True)
    parent_headers = getattr(getattr(current_task, "request", None), "headers", None) or {}
    marked = before_send is not None or parent_headers.get(MAINTENANCE_DELIVERY_HEADER)
    options = {"headers": {MAINTENANCE_DELIVERY_HEADER: True}} if marked else {}
    try:
        celery_app.send_task(TASK_NAMES[claim.phase], args=[claim.job_id], task_id=identifier, retry=False, **options)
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
    failures = int(outcome != "sent")
    try:
        _record_attempt(attempt, outcome, settings)
    except Exception as exc:
        failures += 1
        _log("outbox.result_write_failed", "DISPATCH_RESULT_WRITE_FAILED", claim,
             attempt=attempt.number, exc=exc, dispatch="unknown", level=logging.ERROR)
    return DispatchResult(1, int(outcome == "sent"), failures, outcome == "uncertain")


def dispatch(only_id=None, limit=None):
    """Publish up to the configured batch limit of due outbox records."""
    settings = get_settings()
    limit = min(setting_value(settings, "outbox_batch_size"),
                max(1, limit) if limit is not None else setting_value(settings, "outbox_batch_size"))
    with database_session() as session:
        query = select(DispatchOutbox.id).where(*_due(database_now(session)))
        if only_id is not None:
            query = query.where(DispatchOutbox.id == only_id)
        identifiers = session.scalars(query.order_by(DispatchOutbox.created_at, DispatchOutbox.id).limit(limit)).all()
    sent = 0
    for identifier in identifiers:
        result = publish_outbox_item(identifier, settings)
        sent += result.acknowledged
        if result.broker_unavailable:
            break
    return sent


if __name__ == "__main__":
    print("Published outbox messages:", dispatch())

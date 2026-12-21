"""Durable execution authority for the existing ingestion and indexing workers."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import logging
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from sqlalchemy import func, select

from app.core.access import current_principal
from app.core.config import setting_value
from app.core.failures import Failure
from app.core.logging import report_failure
from app.db.models.account import AppUser, DispatchOutbox
from app.db.models.ingestion_job import IngestionJob
from app.db.models.project import Project
from app.db.repositories.job_repository import JobRepository
from app.db.session import database_session
from app.schemas.ingestion import IngestionJobStatus as Status, TERMINAL_JOB_STATUSES
from app.services.account_usage import event, lock_entitlement, lock_job_reservation


Phase = Literal["extraction", "index"]
DISPATCHABLE_OUTBOX_STATES = ("pending", "publishing", "sent", "uncertain")
STAGES = {
    "extraction": {Status.EXTRACTING_METADATA, Status.EXTRACTING_TRANSCRIPT, Status.CHUNKING},
    "index": {Status.EMBEDDING, Status.INDEXING},
}
logger = logging.getLogger(__name__)


def execution_publication_id(job_id, generation):
    return str(uuid5(NAMESPACE_URL, f"creatorlens-execution:{job_id}:{generation}"))


@dataclass(frozen=True, slots=True)
class ExecutionClaim:
    job_id: str
    project_id: str
    reservation_id: str
    user_id: str
    phase: Phase
    generation: int
    extraction_generation: int | None = None

    @property
    def outbox_id(self) -> str:
        return self.job_id if self.phase == "extraction" else f"index:{self.job_id}"

    @property
    def publication_id(self) -> str:
        return execution_publication_id(self.job_id, self.generation)


class ExecutionRejected(HTTPException):
    """Execution has no authority for the requested operation."""

    def __init__(self, failure: Failure):
        super().__init__(409, failure.public_message)
        self.failure = failure


current_execution: ContextVar[ExecutionClaim | None] = ContextVar("current_execution", default=None)


@contextmanager
def execution_scope(claim: ExecutionClaim | None):
    token = current_execution.set(claim)
    try:
        yield
    finally:
        current_execution.reset(token)


def database_now(session) -> datetime:
    # Read after locks. PostgreSQL now() is fixed at transaction start.
    if session.get_bind().dialect.name == "postgresql":
        return session.scalar(select(func.clock_timestamp()))
    return datetime.now(UTC)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def initialize_deadlines(session, job: IngestionJob, settings) -> None:
    if job.execution_deadline_at is not None:
        raise ValueError("An execution deadline is assigned only once.")
    now = database_now(session)
    job.execution_deadline_at = now + timedelta(seconds=setting_value(settings, "ingestion_execution_deadline_seconds"))
    # At PENDING/generation zero this is the queue expiration. A claim replaces it.
    job.lease_expires_at = min(
        job.execution_deadline_at,
        now + timedelta(seconds=setting_value(settings, "ingestion_queue_deadline_seconds")),
    )


def reject(code: str, boundary: str, claim: ExecutionClaim | None = None, **context) -> None:
    failure = Failure(
        code, "execution", boundary, "The analysis execution is no longer authorized for this operation.",
        dispatch="not_sent" if boundary.startswith("provider_") else None, retryable=False,
    )
    fields = ({
        "job_id": claim.job_id, "project_id": claim.project_id, "reservation_id": claim.reservation_id,
        "outbox_id": claim.outbox_id, "execution_phase": claim.phase, "execution_generation": claim.generation,
    } if claim else {})
    report_failure(logger, "execution.authority_rejected", failure,
                   level=logging.INFO if code == "DUPLICATE_EXECUTION_CLAIM" else logging.WARNING, **fields, **context)
    raise ExecutionRejected(failure)


def require_execution(boundary: str, phase: Phase | None = None) -> ExecutionClaim:
    claim = current_execution.get()
    principal = current_principal.get()
    if claim is None or principal is None or principal.user_id != claim.user_id or (phase and phase != claim.phase):
        reject("EXECUTION_CONTEXT_REQUIRED", boundary, claim, expected_execution_phase=phase)
    return claim


def matching_outbox(session, claim: ExecutionClaim, *, lock=False) -> DispatchOutbox | None:
    outbox = session.get(DispatchOutbox, claim.outbox_id, populate_existing=True, with_for_update=lock)
    task = "creatorlens.ingest_project" if claim.phase == "extraction" else "creatorlens.index_project"
    if not outbox or (outbox.argument, outbox.reservation_id, outbox.task_name) != (
        claim.job_id, claim.reservation_id, task,
    ):
        return None
    return outbox


def claim_phase(session, job, reservation, phase: Phase, settings, delivery_id: str | None):
    """Claim the phase inside the caller's locked entitlement/job/reservation transaction."""
    claim = ExecutionClaim(job.id, job.project_id, reservation.id, reservation.user_id,
                           phase, job.execution_generation + 1)
    boundary = "claim_" + phase
    outbox = matching_outbox(session, claim, lock=True)
    if not outbox or (delivery_id and delivery_id != claim.outbox_id):
        reject("EXECUTION_OUTBOX_MISMATCH", boundary, claim)
    if outbox.state == "claimed":
        reject("DUPLICATE_EXECUTION_CLAIM", boundary, claim)
    if outbox.state not in DISPATCHABLE_OUTBOX_STATES:
        reject("EXECUTION_OUTBOX_MISMATCH", boundary, claim)
    if job.execution_deadline_at is None:
        reject("LEGACY_EXECUTION_UNVERIFIED", boundary, claim)
    if phase == "extraction":
        if job.status != Status.PENDING or job.execution_generation != 0 or job.lease_expires_at is None:
            reject("EXECUTION_PHASE_MISMATCH", boundary, claim)
        from app.services.provider_admission import paid_configuration
        paid_configuration(settings, "extraction")
        target, duration = Status.EXTRACTING_METADATA, "ingestion_extraction_lease_seconds"
    else:
        lineage = job.extraction_generation or job.execution_generation
        extraction = ExecutionClaim(job.id, job.project_id, reservation.id, reservation.user_id,
                                    "extraction", lineage)
        ingested = matching_outbox(session, extraction)
        if (job.status != Status.CHUNKING or job.execution_generation < 1 or job.lease_expires_at is not None
                or not ingested or ingested.state != "claimed" or reservation.state != "processing"):
            reject("EXECUTION_PHASE_MISMATCH", boundary, claim)
        from app.db.repositories.extraction_receipt_repository import verify_receipts
        claim = ExecutionClaim(job.id, job.project_id, reservation.id, reservation.user_id,
                               phase, claim.generation, lineage)
        project = lock_execution_project(session, claim, boundary)
        verify_receipts(session, claim, project, boundary)
        job.extraction_generation = lineage
        target, duration = Status.EMBEDDING, "ingestion_index_lease_seconds"
    now = database_now(session)
    if phase == "extraction" and now >= _utc(job.lease_expires_at):
        reject("QUEUE_EXPIRED", boundary, claim)
    deadline = _utc(job.execution_deadline_at)
    if now >= deadline:
        reject("EXECUTION_EXPIRED", boundary, claim)
    JobRepository(session).transition(job.id, target)
    job.execution_generation = claim.generation
    job.lease_expires_at = min(deadline, now + timedelta(seconds=setting_value(settings, duration)))
    reservation.state = "processing"
    outbox.state = "claimed"
    outbox.next_attempt_at = None
    event(session, claim.user_id, "ingestion_claimed" if phase == "extraction" else "index_claimed", outbox.id)
    return claim


def lock_execution_project(session, claim: ExecutionClaim, boundary: str) -> Project:
    project = session.get(Project, claim.project_id, with_for_update=True, populate_existing=True)
    if project is None or project.owner_user_id != claim.user_id:
        reject("EXECUTION_OWNERSHIP_MISMATCH", boundary, claim)
    return project


def lock_job_scope(session, job_id, *, owner_user_id=None):
    """Lock an exact job/reservation for a relay or recovery with no user token."""
    job = session.get(IngestionJob, job_id)
    project = session.get(Project, job.project_id) if job else None
    if (not project or not project.owner_user_id
            or (owner_user_id is not None and project.owner_user_id != owner_user_id)
            or lock_entitlement(session, project.owner_user_id) is None):
        return None, None
    job = JobRepository(session).get_for_update(job_id)
    if job is None or job.project_id != project.id:
        return None, None
    return job, lock_job_reservation(session, job, project.owner_user_id)


def lock_execution_job(session, claim: ExecutionClaim, boundary: str) -> IngestionJob:
    if lock_entitlement(session, claim.user_id) is None:
        reject("EXECUTION_OWNERSHIP_MISMATCH", boundary, claim)
    job = JobRepository(session).get_for_update(claim.job_id)
    project = session.get(Project, claim.project_id, populate_existing=True)
    if not job or job.project_id != claim.project_id or not project or project.owner_user_id != claim.user_id:
        reject("EXECUTION_OWNERSHIP_MISMATCH", boundary, claim)
    return job


def validate_locked_execution(session, claim: ExecutionClaim, job: IngestionJob, boundary: str, *, allow_review=False):
    if job.execution_generation != claim.generation:
        reject("STALE_EXECUTION", boundary, claim)
    if claim.phase == "index" and job.extraction_generation != claim.extraction_generation:
        reject("EXTRACTION_RECEIPT_EXECUTION_MISMATCH", boundary, claim)
    if (job.status not in STAGES[claim.phase] or job.lease_expires_at is None
            or job.execution_deadline_at is None or claim.generation < 1):
        reject("EXECUTION_PHASE_MISMATCH", boundary, claim)
    user = session.get(AppUser, claim.user_id, populate_existing=True)
    reservation = lock_job_reservation(session, job, claim.user_id, reservation_id=claim.reservation_id)
    states = {"processing", "needs_reconciliation"} if allow_review else {"processing"}
    if not user or user.status != "active" or not reservation or reservation.state not in states:
        reject("EXECUTION_OWNERSHIP_MISMATCH", boundary, claim)
    outbox = matching_outbox(session, claim)
    if not outbox or outbox.state != "claimed":
        reject("EXECUTION_OUTBOX_MISMATCH", boundary, claim)
    check_live_deadline(session, job, claim, boundary)
    return reservation


def check_live_deadline(session, job, claim, boundary):
    if database_now(session) >= min(_utc(job.lease_expires_at), _utc(job.execution_deadline_at)):
        reject("EXECUTION_EXPIRED", boundary, claim)


def fence(session, claim: ExecutionClaim, boundary: str):
    job = lock_execution_job(session, claim, boundary)
    return job, validate_locked_execution(session, claim, job, boundary)


def fence_write(session, project_id: str, boundary: str, phase: Phase | None = None) -> IngestionJob | None:
    """Existing non-worker storage calls continue under their original authorization."""
    if current_execution.get() is None:
        return
    claim = require_execution(boundary, phase)
    if claim.project_id != project_id:
        reject("EXECUTION_OWNERSHIP_MISMATCH", boundary, claim)
    job, _ = fence(session, claim, boundary)
    return job


def checkpoint(project_id: str, boundary: str, phase: Phase) -> None:
    """Check before external work, releasing all SQL locks before returning."""
    if current_execution.get() is not None:
        with database_session() as session:
            fence_write(session, project_id, boundary, phase)


def invalidate_execution(session, claim: ExecutionClaim, *, expired_only: bool = False) -> bool:
    """Revoke the named generation without settling credit or provider exposure."""
    job = lock_execution_job(session, claim, "execution_invalidation")
    if job.status in TERMINAL_JOB_STATUSES or job.execution_generation != claim.generation:
        return False
    reservation = lock_job_reservation(session, job, claim.user_id, reservation_id=claim.reservation_id)
    if reservation is None:
        reject("EXECUTION_OWNERSHIP_MISMATCH", "execution_invalidation", claim)
    if not matching_outbox(session, claim):
        reject("EXECUTION_OUTBOX_MISMATCH", "execution_invalidation", claim)
    if expired_only:
        until = job.lease_expires_at or job.execution_deadline_at
        if until is None or database_now(session) < _utc(until):
            return False
    code = ("QUEUE_EXPIRED" if job.status == Status.PENDING else "EXECUTION_EXPIRED") if expired_only else "STALE_EXECUTION"
    end_execution(session, job, claim, code)
    return True


def end_execution(session, job, claim, code, *, message="Execution ended. Financial review is independent.",
                  log_invalidation=True):
    """Close a revalidated, locked nonterminal job while preserving financial state."""
    JobRepository(session).fail(job.id, error_code=code, error_message=message)
    job.execution_generation += 1
    job.lease_expires_at = None
    if log_invalidation:
        report_failure(
            logger, "execution.invalidated", Failure(code, "execution", "execution_invalidation", "Execution authority revoked."),
            level=logging.INFO, job_id=claim.job_id, project_id=claim.project_id, reservation_id=claim.reservation_id,
            outbox_id=claim.outbox_id, execution_phase=claim.phase, execution_generation=claim.generation,
        )

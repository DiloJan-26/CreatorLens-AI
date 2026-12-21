"""Bounded recovery decisions for T03 or an explicit maintenance caller."""

from dataclasses import dataclass
import logging

from sqlalchemy import literal, or_, select

from app.core.config import get_settings, setting_value
from app.core.failures import Failure
from app.core.indexing_failures import RECOVERABLE_INDEX_CODES
from app.core.logging import report_failure
from app.db.models.account import ACTIVE_STATES, AnalysisReservation, AppUser, DispatchOutbox, ProviderOperation
from app.db.models.ingestion_job import IngestionJob
from app.db.models.project import Project
from app.db.repositories.extraction_receipt_repository import verify_receipts
from app.db.repositories.job_repository import JobRepository
from app.db.repositories.project_repository import ProjectRepository
from app.db.session import database_session
from app.schemas.ingestion import IngestionJobStatus as Status, TERMINAL_JOB_STATUSES
from app.services.execution_authority import (
    ExecutionClaim, ExecutionRejected, STAGES, _utc, database_now, end_execution, lock_execution_project,
    lock_job_scope, matching_outbox,
)


logger = logging.getLogger(__name__)
UNRESOLVED_OPERATIONS = ("admitted", "running", "needs_reconciliation")


@dataclass(frozen=True, slots=True)
class RecoveryResult:
    job_id: str
    action: str
    reason: str
    reservation_id: str | None = None
    reconciliation_required: bool = False
    provider_exposure: str | None = None
    outbox_id: str | None = None
    provider_operation_id: str | None = None


def _provider_exposure(session, reservation_id):
    operations = select(ProviderOperation.id).where(ProviderOperation.reservation_id == reservation_id).limit(1)
    unresolved = session.scalar(operations.where(ProviderOperation.state.in_(UNRESOLVED_OPERATIONS)))
    if unresolved:
        return "unresolved", unresolved
    recorded = session.scalar(operations)
    return ("recorded_outcomes", recorded) if recorded else ("none", None)


def _report(claim, code, event, retry_count, exposure, provider_operation_id):
    report_failure(
        logger, event, Failure(code, "execution", "recovery", "Execution recovery evaluated."),
        level=logging.INFO, job_id=claim.job_id, project_id=claim.project_id, reservation_id=claim.reservation_id,
        outbox_id=claim.outbox_id, execution_generation=claim.generation, attempt=retry_count,
        provider_exposure=exposure, provider_operation_id=provider_operation_id,
    )


def recover_job(job_id, *, settings=None, owner_user_id=None) -> RecoveryResult:
    """Fence expired work or durably requeue a receipt-backed local index attempt."""
    settings = settings if settings is not None else get_settings()
    with database_session() as session:
        job, reservation = lock_job_scope(session, job_id, owner_user_id=owner_user_id)
        if job is None or reservation is None:
            return RecoveryResult(job_id, "review", "EXECUTION_OWNERSHIP_UNVERIFIED", reconciliation_required=True)
        if job.status in TERMINAL_JOB_STATUSES:
            exposure, operation_id = _provider_exposure(session, reservation.id)
            return RecoveryResult(
                job_id, "unchanged", job.error_code or "TERMINAL_JOB", reservation.id, reservation.state in ACTIVE_STATES,
                exposure, provider_operation_id=operation_id,
            )
        now = database_now(session)
        deadline = _utc(job.execution_deadline_at) if job.execution_deadline_at is not None else None
        expired = deadline is None or now >= deadline
        lease_expired = job.lease_expires_at is not None and now >= _utc(job.lease_expires_at)
        indexing = job.status in STAGES["index"]
        interrupted = job.status in {Status.EXTRACTING_METADATA, Status.EXTRACTING_TRANSCRIPT} or indexing
        missing_lease = job.lease_expires_at is None and (job.status == Status.PENDING or interrupted)
        missing_handoff = (job.status == Status.CHUNKING and job.lease_expires_at is None
                           and session.get(DispatchOutbox, f"index:{job.id}") is None)
        if not expired and not lease_expired and not missing_lease and not missing_handoff:
            return RecoveryResult(job_id, "unchanged", "EXECUTION_NOT_EXPIRED", reservation.id)

        phase = "index" if indexing or job.status == Status.CHUNKING else "extraction"
        # Before this migration, indexing could only be the generation immediately after extraction.
        lineage = job.extraction_generation or (job.execution_generation - 1 if indexing else job.execution_generation)
        claim = ExecutionClaim(job.id, job.project_id, reservation.id, reservation.user_id,
                               phase, job.execution_generation, lineage if phase == "index" else None)
        outbox = matching_outbox(session, claim, lock=True)
        try:
            project = lock_execution_project(session, claim, "execution_recovery")
        except ExecutionRejected as exc:
            return RecoveryResult(job_id, "review", exc.failure.code, reconciliation_required=True)
        now = database_now(session)
        exposure, operation_id = _provider_exposure(session, reservation.id)
        user = session.get(AppUser, claim.user_id, populate_existing=True)

        if deadline is None:
            code = "LEGACY_EXECUTION_UNVERIFIED"
        elif missing_lease:
            code = "EXECUTION_LEASE_UNVERIFIED"
        elif job.status == Status.PENDING:
            code = "QUEUE_EXPIRED" if now < deadline else "EXECUTION_EXPIRED"
        elif missing_handoff:
            code = "INDEX_HANDOFF_UNVERIFIED"
        elif now >= deadline:
            code = "EXECUTION_EXPIRED"
        elif not indexing:
            code = "EXTRACTION_INTERRUPTED"
        elif reservation.state != "processing" or not user or user.status != "active" or exposure == "unresolved":
            code = "INDEX_RECOVERY_REVIEW_REQUIRED"
        elif job.retry_count >= setting_value(settings, "indexing_recovery_max_attempts"):
            code = "INDEX_RECOVERY_EXHAUSTED"
        elif job.error_code and job.error_code not in RECOVERABLE_INDEX_CODES:
            code = job.error_code
        elif not outbox or outbox.state != "claimed" or lineage < 1 or lineage >= claim.generation:
            code = "INDEX_HANDOFF_UNVERIFIED"
        elif outbox.attempts >= setting_value(settings, "outbox_max_attempts"):
            code = "DISPATCH_ATTEMPTS_EXHAUSTED"
        else:
            extraction = ExecutionClaim(job.id, job.project_id, reservation.id, reservation.user_id,
                                        "extraction", lineage)
            try:
                ingested = matching_outbox(session, extraction)
                if not ingested or ingested.state != "claimed":
                    code = "INDEX_HANDOFF_UNVERIFIED"
                else:
                    verify_receipts(session, claim, project, "execution_recovery")
                    code = None if database_now(session) < deadline else "EXECUTION_EXPIRED"
            except ExecutionRejected as exc:
                code = exc.failure.code

        if code is None:
            reason = "INDEX_PUBLICATION_REBUILD" if job.index_publication_digest else "INDEX_INTERRUPTION_REBUILD"
            JobRepository(session).restart_for_retry(job.id, Status.CHUNKING)
            job.retry_count += 1
            job.extraction_generation = lineage
            job.lease_expires_at = None
            outbox.state = "pending"
            outbox.next_attempt_at = None
            _report(claim, reason, "execution.index_recovery_queued", job.retry_count, exposure, operation_id)
            return RecoveryResult(job.id, "index_requeued", reason, reservation.id, False, exposure, outbox.id, operation_id)

        end_execution(session, job, claim, code)
        ProjectRepository(session).update_status(job.project_id, "failed")
        if outbox and outbox.state != "claimed":
            from app.workers.dispatch_outbox import close_outbox
            close_outbox(outbox, "exhausted" if code == "DISPATCH_ATTEMPTS_EXHAUSTED" else "closed")
        needs_review = reservation.state in ACTIVE_STATES
        if needs_review:
            _report(claim, code, "execution.reconciliation_required", job.retry_count, exposure, operation_id)
        return RecoveryResult(job.id, "closed", code, reservation.id, needs_review, exposure,
                              provider_operation_id=operation_id)


def execution_candidates(session, *, owner_user_id=None, after=None, limit):
    now = database_now(session)
    job = IngestionJob
    reservation = AnalysisReservation
    query = select(job.id, reservation.user_id, reservation.id.label("reservation_id")).join(
        Project, Project.id == job.project_id,
    ).join(reservation, (reservation.job_id == job.id) & (reservation.project_id == job.project_id)
           & (reservation.user_id == Project.owner_user_id)).where(
        job.status.not_in(TERMINAL_JOB_STATUSES), reservation.state.in_(ACTIVE_STATES),
        or_(job.lease_expires_at <= now, job.execution_deadline_at <= now, job.execution_deadline_at.is_(None),
            job.lease_expires_at.is_(None) & job.status.in_(
                (Status.PENDING, Status.EXTRACTING_METADATA, Status.EXTRACTING_TRANSCRIPT, *STAGES["index"])),
            (job.status == Status.CHUNKING) & job.lease_expires_at.is_(None)
            & ~select(DispatchOutbox.id).where(DispatchOutbox.id == literal("index:") + job.id).exists()),
    )
    if owner_user_id is not None:
        query = query.where(reservation.user_id == owner_user_id)
    if after is not None:
        query = query.where(job.id > after)
    return session.execute(query.order_by(job.id).limit(limit)).all()


def recover_executions(*, limit=None, owner_user_id=None) -> list[RecoveryResult]:
    """Visit a bounded batch. Dispatch due rows separately after this call."""
    settings = get_settings()
    batch_size = setting_value(settings, "outbox_batch_size")
    if limit is not None:
        batch_size = max(1, min(batch_size, limit))
    with database_session() as session:
        candidates = execution_candidates(session, owner_user_id=owner_user_id, limit=batch_size)
    return [recover_job(row.id, settings=settings, owner_user_id=row.user_id) for row in candidates]

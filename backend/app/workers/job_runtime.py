import logging

from celery import Task
from fastapi import HTTPException
from sqlalchemy import select

from app.core.access import owned_project, require_principal
from app.core.config import get_settings, setting_value
from app.core.failures import Failure, classify_failure
from app.core.indexing_failures import RECOVERABLE_INDEX_CODES, classify_index_failure
from app.core.logging import report_failure
from app.db.models.account import ACTIVE_STATES, DispatchOutbox, ProviderOperation
from app.db.repositories.extraction_receipt_repository import verify_completion
from app.db.repositories.job_repository import (
    InvalidIngestionJobTransitionError, JobRepository, report_terminal_job,
)
from app.db.repositories.project_repository import ProjectRepository
from app.db.session import database_session
from app.extraction.bounded_provider import ProviderReconciliationWriteFailed
from app.extraction.policy import ExtractionSafetyError
from app.schemas.ingestion import (
    IngestionJobStatus,
    TERMINAL_JOB_STATUSES,
)
from app.services.account_usage import (
    complete_reserved_analysis, lock_entitlement, lock_job_reservation, settle,
)
from app.services.execution_authority import (
    ExecutionRejected, _utc, check_live_deadline, current_execution, database_now, end_execution, fence,
    lock_execution_project, reject, require_execution,
    validate_locked_execution,
)


logger = logging.getLogger(__name__)
HISTORICAL_EXTRACTION_REVIEW = "HISTORICAL_EXTRACTION_REVIEW"


class WorkerTaskFailedError(RuntimeError):
    """Safe exception surfaced to Celery after job failure is persisted."""

    def __init__(self, message, *, operation_error=None, recording_error=None):
        super().__init__(message)
        self.operation_error = operation_error
        self.recording_error = recording_error
        if operation_error is not None:
            self.failure = operation_error.failure


class ReservationIdentityError(HTTPException):
    """The terminal write does not match an authorized analysis."""


def job_context(job_id: str) -> tuple[str, IngestionJobStatus]:
    with database_session() as session:
        job = JobRepository(session).get(job_id)
        if job is None:
            raise WorkerTaskFailedError("Persisted ingestion job was not found.")
        return job.project_id, IngestionJobStatus(job.status)


def transition_job(job_id: str, target: IngestionJobStatus) -> None:
    claim = require_execution("job_transition")
    if claim.job_id != job_id:
        reject("EXECUTION_OWNERSHIP_MISMATCH", "job_transition", claim)
    targets = {
        "extraction": {IngestionJobStatus.EXTRACTING_TRANSCRIPT},
        "index": {IngestionJobStatus.INDEXING},
    }
    if target not in targets[claim.phase]:
        reject("EXECUTION_PHASE_MISMATCH", "job_transition", claim)
    with database_session() as session:
        fence(session, claim, "job_transition")
        JobRepository(session).transition(job_id, target)


def set_job_task_id(job_id: str, task_id: str) -> None:
    with database_session() as session:
        JobRepository(session).set_task_id(job_id, task_id)


def _locked_owned_job(session, job_id, project_id):
    principal = require_principal()
    project = owned_project(session, project_id, principal)
    entitlement = lock_entitlement(session, principal.user_id)
    job = JobRepository(session).get_for_update(job_id)
    if entitlement is None or job is None or job.project_id != project_id:
        _identity_conflict(job_id, project_id)
    return project, job, principal.user_id


def _locked_reservation(session, job, user_id, boundary, phase=None):
    if job.execution_deadline_at is not None or current_execution.get() is not None:
        claim = require_execution(boundary, phase)
        if (claim.job_id, claim.project_id, claim.user_id) != (job.id, job.project_id, user_id):
            reject("EXECUTION_OWNERSHIP_MISMATCH", boundary, claim)
        reservation = validate_locked_execution(session, claim, job, boundary, allow_review=boundary == "job_failure")
        lock_execution_project(session, claim, boundary)
        check_live_deadline(session, job, claim, boundary)
        return reservation
    # Historical internal terminal recording only. Worker delivery cannot claim these jobs.
    outbox = session.get(DispatchOutbox, job.id, populate_existing=True)
    reservation_id = outbox.reservation_id if outbox else None
    reservation = lock_job_reservation(session, job, user_id, reservation_id=reservation_id)
    if reservation is None:
        _identity_conflict(job.id, job.project_id, reservation_id)
    return reservation


def _identity_conflict(job_id, project_id, reservation_id=None):
    report_failure(
        logger, "worker.reservation_identity_mismatch",
        Failure("RESERVATION_IDENTITY_MISMATCH", "worker", "terminal_recording",
                "The job does not match the owned analysis reservation."),
        level=logging.WARNING, job_id=job_id, project_id=project_id, reservation_id=reservation_id,
    )
    raise ReservationIdentityError(409, "The job does not match the owned analysis reservation.")


def complete_indexed_job(job_id: str, project_id: str, target: IngestionJobStatus) -> None:
    """Publish indexed readiness and settle its analysis credit in one transaction."""
    if target not in {IngestionJobStatus.READY, IngestionJobStatus.PARTIAL_READY}:
        raise ValueError("Only successful indexing can complete an analysis.")
    reservation_id = None
    try:
        with database_session() as session:
            project, job, user_id = _locked_owned_job(session, job_id, project_id)
            current = IngestionJobStatus(job.status)
            if current in TERMINAL_JOB_STATUSES:
                report_terminal_job(job, duplicate=current == target)
                if current == target:
                    return
                raise HTTPException(409, "The job already has a different terminal result.")
            reservation = _locked_reservation(session, job, user_id, "job_completion", "index")
            reservation_id = reservation.id
            if reservation.state not in {"reserved", "processing"}:
                raise HTTPException(409, "Unresolved analysis cannot complete automatically.")
            claim = current_execution.get()
            if claim is not None:
                verify_completion(session, claim, job, project, target)
                check_live_deadline(session, job, claim, "job_completion")
            JobRepository(session).transition(job_id, target)
            job.lease_expires_at = None
            ProjectRepository(session).update_status(project_id, target.value.lower())
            complete_reserved_analysis(session, project, reservation, False)
    except (HTTPException, InvalidIngestionJobTransitionError, ExecutionRejected):
        raise
    except Exception as exc:
        report_failure(
            logger, "worker.completion_recording_failed",
            Failure("COMPLETION_RECORDING_FAILED", "worker", "indexing", "Job completion could not be recorded."),
            exc, job_id=job_id, project_id=project_id, reservation_id=reservation_id,
        )
        raise


def _verified_historical_no_dispatch(session, claim, reservation, failure: Failure) -> bool:
    if (failure.code != HISTORICAL_EXTRACTION_REVIEW or failure.subsystem != "extraction"
            or failure.stage != "provider_admission" or failure.status != 409
            or failure.dispatch != "not_sent" or failure.response_received is not False
            or failure.outcome is not None or failure.reconciliation is True
            or failure.provider_operation_id is not None or failure.provider_status is not None
            or claim is None or claim.phase != "extraction" or reservation.state != "processing"):
        return False
    # The locked claim already verifies its claimed outbox. Extraction cannot
    # have handed off to indexing, and no slot may have admitted a provider operation.
    return (session.scalar(select(DispatchOutbox.id).where(
        DispatchOutbox.reservation_id == reservation.id, DispatchOutbox.id != claim.outbox_id,
    ).limit(1)) is None and session.scalar(select(ProviderOperation.id).where(
        ProviderOperation.reservation_id == reservation.id,
    ).limit(1)) is None)


def retry_or_fail_job(
    task: Task,
    *,
    job_id: str,
    project_id: str,
    exc: Exception,
    error_code: str,
    fallback_message: str,
) -> IngestionJobStatus:
    if isinstance(exc, ExecutionRejected) and error_code != "INDEXING_FAILED":
        raise WorkerTaskFailedError(exc.failure.public_message) from None
    stage = "indexing" if error_code == "INDEXING_FAILED" else "ingestion"
    failure = classify_failure(exc, Failure(error_code, "worker", stage, fallback_message))
    if error_code == "INDEXING_FAILED":
        failure = classify_index_failure(exc, "completion", "INDEX_COMPLETION_INTERRUPTED")
    safe_message = safe_worker_error(exc, fallback=failure.public_message)
    report_failure(logger, "worker.operation_failed", failure, exc, job_id=job_id, project_id=project_id,
                   task_id=getattr(getattr(task, "request", None), "id", None),
                   level=logging.WARNING if failure.status and failure.status < 500 else logging.ERROR)
    message = f"{safe_message} Analysis requires review; no automatic paid retry."
    operation_error = exc if isinstance(exc, ProviderReconciliationWriteFailed) else None
    reservation_id = None
    try:
        with database_session() as session:
            _, job, user_id = _locked_owned_job(session, job_id, project_id)
            current = IngestionJobStatus(job.status)
            if current in TERMINAL_JOB_STATUSES:
                report_terminal_job(job, duplicate=current == IngestionJobStatus.FAILED)
                return current
            reservation = _locked_reservation(session, job, user_id, "job_failure")
            reservation_id = reservation.id
            if reservation.state not in ACTIVE_STATES:
                _identity_conflict(job_id, project_id, reservation.id)
            claim = current_execution.get()
            if error_code == "INDEXING_FAILED" and claim is not None:
                require_execution("index_interruption", "index")
                eligible = (failure.retryable is True and failure.code in RECOVERABLE_INDEX_CODES
                            and job.retry_count < setting_value(get_settings(), "indexing_recovery_max_attempts"))
                if eligible:
                    JobRepository(session).record_retry(
                        job_id, retry_count=job.retry_count, error_code=failure.code, error_message=safe_message,
                    )
                    job.lease_expires_at = min(database_now(session), _utc(job.execution_deadline_at))
                    message = f"{safe_message} Indexing requires local recovery."
                    decision, settlement = "index_recovery_pending", "processing"
                else:
                    # _locked_reservation has revalidated this exact live generation.
                    # A stale or expired worker cannot reach terminal side effects.
                    end_execution(session, job, claim, failure.code, message=safe_message)
                    ProjectRepository(session).update_status(project_id, "failed")
                    settle(session, reservation.id, "needs_reconciliation")
                    from app.services.usage_reconciliation import _credit_decision
                    credit = _credit_decision(session, reservation.id, user_id, apply=True)
                    decision, settlement = "terminal_failure", credit.reason
                    message = (f"{safe_message} Analysis credit released." if credit.credits_released
                               else f"{safe_message} Analysis requires financial review.")
                report_failure(logger, "worker.index_failure_decided", failure, level=logging.WARNING,
                               job_id=job_id, project_id=project_id, reservation_id=reservation.id,
                               execution_phase=claim.phase, execution_generation=claim.generation,
                               recovery_eligible=eligible, recovery_decision=decision, settlement_outcome=settlement)
            elif _verified_historical_no_dispatch(session, claim, reservation, failure):
                end_execution(session, job, claim, failure.code, message=safe_message)
                ProjectRepository(session).update_status(project_id, "failed")
                settle(session, reservation.id, "failed", verified_no_active_work=True)
                message = f"{safe_message} Analysis credit released."
            elif (failure.code != HISTORICAL_EXTRACTION_REVIEW and isinstance(exc, ExtractionSafetyError)
                  and not session.scalar(select(ProviderOperation.id).where(
                      ProviderOperation.reservation_id == reservation.id,
                      ProviderOperation.state.in_(["admitted", "running", "needs_reconciliation"]),
                  ))):
                known_code = failure.code if failure.code != error_code else "EXTRACTION_UNAVAILABLE"
                known_message = (safe_message if known_code != "EXTRACTION_UNAVAILABLE"
                                 else "Bounded extraction did not provide usable evidence; no provider work remains active.")
                JobRepository(session).fail(job_id, error_code=known_code, error_message=known_message)
                ProjectRepository(session).update_status(project_id, "failed")
                settle(session, reservation.id, "failed", verified_no_active_work=True)
                message = "Bounded extraction unavailable; analysis credit released."
            else:
                JobRepository(session).fail(job_id, error_code=failure.code, error_message=message)
                ProjectRepository(session).update_status(project_id, "failed")
                settle(session, reservation.id, "needs_reconciliation")
            if job.status in TERMINAL_JOB_STATUSES:
                job.lease_expires_at = None
    except (ReservationIdentityError, ExecutionRejected):
        raise WorkerTaskFailedError(safe_message, operation_error=operation_error) from None
    except Exception as recording_error:
        report_failure(logger, "worker.failure_recording_failed", Failure(
            "FAILURE_RECORDING_FAILED", "worker", stage, "Job failure could not be recorded."),
            recording_error, job_id=job_id, project_id=project_id, reservation_id=reservation_id)
        raise WorkerTaskFailedError(safe_message, operation_error=operation_error, recording_error=recording_error) from None
    raise WorkerTaskFailedError(message, operation_error=operation_error) from None


def safe_worker_error(exc: Exception, *, fallback: str) -> str:
    # Public text comes from the originating classification, never from raw upstream errors.
    return fallback

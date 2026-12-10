import logging

from celery import Task
from fastapi import HTTPException
from sqlalchemy import select

from app.core.access import owned_project, require_principal
from app.core.config import get_settings
from app.core.failures import Failure, classify_failure
from app.core.logging import report_failure
from app.db.models.account import ACTIVE_STATES, DispatchOutbox, ProviderOperation
from app.db.repositories.job_repository import (
    InvalidIngestionJobTransitionError, JobRepository, report_terminal_job,
)
from app.db.repositories.project_repository import ProjectRepository
from app.db.session import database_session
from app.extraction.policy import ExtractionSafetyError
from app.schemas.ingestion import (
    IngestionJobStatus,
    TERMINAL_JOB_STATUSES,
)
from app.services.account_usage import (
    complete_reserved_analysis, lock_entitlement, lock_job_reservation, settle,
)


logger = logging.getLogger(__name__)


class WorkerTaskFailedError(RuntimeError):
    """Safe exception surfaced to Celery after job failure is persisted."""


class ReservationIdentityError(HTTPException):
    """The terminal write does not match an authorized analysis."""


def job_context(job_id: str) -> tuple[str, IngestionJobStatus]:
    with database_session() as session:
        job = JobRepository(session).get(job_id)
        if job is None:
            raise WorkerTaskFailedError("Persisted ingestion job was not found.")
        return job.project_id, IngestionJobStatus(job.status)


def transition_job(job_id: str, target: IngestionJobStatus) -> None:
    with database_session() as session:
        JobRepository(session).transition(job_id, target)


def start_or_restart_job(job_id: str, target: IngestionJobStatus) -> bool:
    with database_session() as session:
        repository = JobRepository(session)
        job = repository.get_for_update(job_id)
        if job is None:
            raise WorkerTaskFailedError("Persisted ingestion job was not found.")
        current = IngestionJobStatus(job.status)
        if current in TERMINAL_JOB_STATUSES:
            report_terminal_job(job)
            return False
        if current == IngestionJobStatus.PENDING or (
            current == IngestionJobStatus.CHUNKING
            and target == IngestionJobStatus.EMBEDDING
        ):
            repository.transition(job_id, target)
        else:
            repository.restart_for_retry(job_id, target)
        return True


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


def _locked_reservation(session, job, user_id):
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
            reservation = _locked_reservation(session, job, user_id)
            reservation_id = reservation.id
            if reservation.state not in {"reserved", "processing"}:
                raise HTTPException(409, "Unresolved analysis cannot complete automatically.")
            JobRepository(session).transition(job_id, target)
            ProjectRepository(session).update_status(project_id, target.value.lower())
            complete_reserved_analysis(session, project, reservation, False)
    except (HTTPException, InvalidIngestionJobTransitionError):
        raise
    except Exception as exc:
        report_failure(
            logger, "worker.completion_recording_failed",
            Failure("COMPLETION_RECORDING_FAILED", "worker", "indexing", "Job completion could not be recorded."),
            exc, job_id=job_id, project_id=project_id, reservation_id=reservation_id,
        )
        raise


def retry_or_fail_job(
    task: Task,
    *,
    job_id: str,
    project_id: str,
    exc: Exception,
    error_code: str,
    fallback_message: str,
) -> IngestionJobStatus:
    stage = "indexing" if error_code == "INDEXING_FAILED" else "ingestion"
    failure = classify_failure(exc, Failure(error_code, "worker", stage, fallback_message))
    safe_message = safe_worker_error(exc, fallback=failure.public_message)
    report_failure(logger, "worker.operation_failed", failure, exc, job_id=job_id, project_id=project_id,
                   task_id=getattr(getattr(task, "request", None), "id", None),
                   level=logging.WARNING if failure.status and failure.status < 500 else logging.ERROR)
    message = f"{safe_message} Analysis requires review; no automatic paid retry."
    reservation_id = None
    try:
        with database_session() as session:
            _, job, user_id = _locked_owned_job(session, job_id, project_id)
            current = IngestionJobStatus(job.status)
            if current in TERMINAL_JOB_STATUSES:
                report_terminal_job(job, duplicate=current == IngestionJobStatus.FAILED)
                return current
            reservation = _locked_reservation(session, job, user_id)
            reservation_id = reservation.id
            if reservation.state not in ACTIVE_STATES:
                _identity_conflict(job_id, project_id, reservation.id)
            uncertain = session.scalar(select(ProviderOperation.id).where(
                ProviderOperation.reservation_id == reservation.id,
                ProviderOperation.state.in_(["admitted", "running", "needs_reconciliation"]),
            ))
            if isinstance(exc, ExtractionSafetyError) and not uncertain:
                known_code = failure.code if failure.code != error_code else "EXTRACTION_UNAVAILABLE"
                known_message = (safe_message if known_code != "EXTRACTION_UNAVAILABLE"
                                 else "Bounded extraction did not provide usable evidence; no provider work remains active.")
                JobRepository(session).fail(job_id, error_code=known_code, error_message=known_message)
                ProjectRepository(session).update_status(project_id, "failed")
                settle(session, reservation.id, "failed", verified_no_active_work=True)
                message = "Bounded extraction unavailable; analysis credit released."
            else:
                JobRepository(session).fail(job_id, error_code=failure.code, error_message=message)
                settle(session, reservation.id, "needs_reconciliation")
    except ReservationIdentityError:
        raise WorkerTaskFailedError(safe_message) from None
    except Exception as recording_error:
        report_failure(logger, "worker.failure_recording_failed", Failure(
            "FAILURE_RECORDING_FAILED", "worker", stage, "Job failure could not be recorded."),
            recording_error, job_id=job_id, project_id=project_id, reservation_id=reservation_id)
        raise WorkerTaskFailedError(safe_message) from None
    raise WorkerTaskFailedError(message) from None


def safe_worker_error(exc: Exception, *, fallback: str) -> str:
    # Public text comes from the originating classification, never from raw upstream errors.
    return fallback

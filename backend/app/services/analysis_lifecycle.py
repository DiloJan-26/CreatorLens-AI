"""Owner controls for exact analysis attempts and workspace visibility."""

from contextlib import contextmanager
import logging
from typing import Literal

from fastapi import HTTPException
from sqlalchemy import and_, exists, literal, select
from sqlalchemy.orm import aliased

from app.core.access import require_principal
from app.core.failures import Failure, OperationalHTTPError, classify_failure
from app.core.logging import bind_diagnostics, report_failure
from app.db.models.account import ACTIVE_STATES, AnalysisReservation, DispatchOutbox, ProviderOperation
from app.db.models.ingestion_job import IngestionJob
from app.db.models.project import Project
from app.db.repositories.project_repository import ProjectRepository
from app.db.session import database_session
from app.schemas.ingestion import (
    OWNER_CANCELLED, TERMINAL_JOB_STATUSES, AnalysisLifecycle, AnalysisVisibilityResponse,
    CancellationResponse, IngestionJobStatus as Status, terminal_reason,
)
from app.services import usage_reconciliation
from app.services.account_usage import reservation_disposition
from app.services.execution_authority import (
    DISPATCHABLE_OUTBOX_STATES, STAGES, ExecutionClaim, _utc, database_now, end_execution,
    lock_execution_project, lock_job_scope,
)
from app.services.provider_settlement import EXTRACTION_KINDS, lock_reservation_scope
from app.workers.dispatch_outbox import TASK_NAMES, close_outbox


WorkspaceVisibility = Literal["active", "archived", "history"]
logger = logging.getLogger(__name__)


def _record(stage, code, *, exc=None, level=logging.INFO, **fields):
    failure = Failure(code, "analysis_lifecycle", stage, "Analysis lifecycle operation.")
    if exc is not None:
        failure = classify_failure(exc, failure)
    report_failure(logger, f"analysis.{stage}", failure, exc, level=level, **fields)


def _error(status, code, message, stage):
    return OperationalHTTPError(status, message, code=code, subsystem="analysis_lifecycle", stage=stage)


def _not_found(stage):
    return _error(404, "RESOURCE_NOT_FOUND", "Analysis not found.", stage)


@contextmanager
def _write(stage):
    try:
        with database_session() as session:
            yield session
    except HTTPException as exc:
        _record(f"{stage}_denied", "LIFECYCLE_DENIED", exc=exc, level=logging.WARNING)
        raise
    except Exception as exc:
        _record(f"{stage}_persistence_failed", "LIFECYCLE_PERSISTENCE_FAILED", exc=exc, level=logging.ERROR)
        raise _error(503, "LIFECYCLE_PERSISTENCE_FAILED",
                     "The analysis change could not be confirmed. Refresh its status before retrying.", stage) from None


def _outbox_matches(outbox, job, reservation, phase):
    return outbox is not None and (outbox.argument, outbox.reservation_id, outbox.task_name) == (
        job.id, reservation.id, TASK_NAMES[phase],
    )


def _cancellable_phase(job, reservation, extraction, index):
    if (job is None or job.status in TERMINAL_JOB_STATUSES or job.execution_deadline_at is None
            or reservation.state not in ACTIVE_STATES or reservation.archived_at is not None
            or not _outbox_matches(extraction, job, reservation, "extraction")
            or (index is not None and not _outbox_matches(index, job, reservation, "index"))):
        return None
    if job.status == Status.PENDING:
        if job.execution_generation == 0 and extraction.state in DISPATCHABLE_OUTBOX_STATES and index is None:
            return "extraction"
        return None
    if extraction.state != "claimed" or job.execution_generation < 1:
        return None
    if job.status == Status.CHUNKING and job.lease_expires_at is None:
        return "index" if index and index.state in DISPATCHABLE_OUTBOX_STATES else None
    if job.status in STAGES["index"]:
        return "index" if index and index.state == "claimed" else None
    if job.status in STAGES["extraction"] and job.lease_expires_at is not None and index is None:
        return "extraction"
    return None


def _archivable(job):
    return (job is not None and job.status == Status.FAILED
            and job.completed_at is not None and job.lease_expires_at is None)


def _lifecycle(reservation, job, extraction=None, index=None):
    status = job.status if job is not None else None
    code = job.error_code if job is not None else None
    archived = reservation.archived_at
    disposition = reservation_disposition(reservation, status)
    if job is None:
        disposition["job_id"] = None
    return AnalysisLifecycle(
        project_id=reservation.project_id, reservation_id=reservation.id, reservation_state=reservation.state,
        **disposition,
        archived_at=_utc(archived) if archived else None, visibility="archived" if archived else "active",
        error_code=code, terminal_reason=terminal_reason(status, code),
        cancel_eligible=_cancellable_phase(job, reservation, extraction, index) is not None,
        archive_eligible=_archivable(job) and archived is None,
        restore_eligible=_archivable(job) and archived is not None,
    )


def cancel_analysis(project_id: str, job_id: str) -> CancellationResponse:
    principal = require_principal()
    stage = "cancellation"
    bind_diagnostics(project_id=project_id, job_id=job_id)
    _record("cancellation_requested", "CANCELLATION_REQUESTED")
    closed_outboxes = []
    with _write(stage) as session:
        owned_job = session.scalar(
            select(IngestionJob.id).join(Project, Project.id == IngestionJob.project_id).where(
                IngestionJob.id == job_id, Project.id == project_id, Project.owner_user_id == principal.user_id,
            )
        )
        if owned_job is None:
            raise _not_found(stage)
        job, reservation = lock_job_scope(session, job_id, owner_user_id=principal.user_id)
        if job is None or job.project_id != project_id or reservation is None:
            raise _error(409, "CANCELLATION_STATE_CONFLICT", "The exact analysis execution could not be verified.", stage)
        generation = job.execution_generation
        bind_diagnostics(reservation_id=reservation.id)
        applied = job.status not in TERMINAL_JOB_STATUSES
        if applied:
            extraction = session.get(DispatchOutbox, job.id, with_for_update=True, populate_existing=True)
            index = session.get(DispatchOutbox, f"index:{job.id}", with_for_update=True, populate_existing=True)
            phase = _cancellable_phase(job, reservation, extraction, index)
            if phase is None:
                raise _error(409, "CANCELLATION_STATE_CONFLICT", "The current dispatch authority could not be verified.", stage)
            claim = ExecutionClaim(job.id, project_id, reservation.id, principal.user_id, phase, generation,
                                   job.extraction_generation if phase == "index" else None)
            lock_execution_project(session, claim, stage)
            end_execution(session, job, claim, OWNER_CANCELLED, message="The analysis was cancelled.",
                          log_invalidation=False)
            for outbox in (extraction, index):
                if outbox is not None and outbox.state in DISPATCHABLE_OUTBOX_STATES:
                    close_outbox(outbox)
                    closed_outboxes.append(outbox.id)
        snapshot = _lifecycle(reservation, job)

    if not applied:
        _record("terminal_preserved", "TERMINAL_OUTCOME_PRESERVED", execution_generation=generation)
        return CancellationResponse(**snapshot.model_dump(), cancellation_applied=False)

    _record("cancellation_committed", OWNER_CANCELLED, execution_generation=generation + 1)
    for outbox_id in closed_outboxes:
        _record("dispatch_authority_invalidated", OWNER_CANCELLED, outbox_id=outbox_id,
                execution_generation=generation)
    snapshot, verified = _after_cancellation(snapshot, principal.user_id)
    if snapshot.reconciliation_required:
        _record("cancellation_financial_review", "CANCELLATION_FINANCIAL_REVIEW")
    return CancellationResponse(**snapshot.model_dump(), cancellation_applied=True, financial_state_verified=verified)


def _after_cancellation(snapshot, owner):
    reservation_id = snapshot.reservation_id
    try:
        with database_session() as session:
            unclaimed = session.scalars(select(ProviderOperation.id).where(
                ProviderOperation.reservation_id == reservation_id, ProviderOperation.user_id == owner,
                ProviderOperation.project_id == snapshot.project_id,
                ProviderOperation.kind.in_(EXTRACTION_KINDS), ProviderOperation.state == "admitted",
            ).order_by(ProviderOperation.id)).all()
        for identifier in unclaimed:
            usage_reconciliation.reconcile_no_send_operation(identifier, owner_user_id=owner)
        usage_reconciliation.reconcile_failed_reservation(reservation_id, owner_user_id=owner)
    except Exception as exc:
        _record("cancellation_reconciliation_failed", "CANCELLATION_RECONCILIATION_FAILED",
                exc=exc, level=logging.ERROR)
    try:
        with database_session() as session:
            reservation, job = session.execute(select(AnalysisReservation, IngestionJob).join(
                IngestionJob, IngestionJob.id == AnalysisReservation.job_id,
            ).where(
                AnalysisReservation.id == reservation_id, AnalysisReservation.user_id == owner,
                AnalysisReservation.project_id == snapshot.project_id,
                IngestionJob.project_id == snapshot.project_id, IngestionJob.id == snapshot.job_id,
            )).one()
            current = _lifecycle(reservation, job)
        return current, True
    except Exception as exc:
        _record("cancellation_snapshot_failed", "CANCELLATION_SNAPSHOT_FAILED", exc=exc, level=logging.ERROR)
        return snapshot, False


def set_analysis_visibility(project_id: str, reservation_id: str, *, archived: bool) -> AnalysisVisibilityResponse:
    principal = require_principal()
    stage = "archive" if archived else "restore"
    bind_diagnostics(project_id=project_id, reservation_id=reservation_id)
    with _write(stage) as session:
        owned = session.scalar(
            select(AnalysisReservation.id).join(Project, Project.id == AnalysisReservation.project_id).where(
                AnalysisReservation.id == reservation_id, AnalysisReservation.user_id == principal.user_id,
                Project.id == project_id, Project.owner_user_id == principal.user_id,
            )
        )
        if owned is None:
            raise _not_found(stage)
        _, job, reservation = lock_reservation_scope(session, reservation_id, owner_user_id=principal.user_id)
        if reservation is None or reservation.project_id != project_id or not _archivable(job):
            code = "ANALYSIS_ARCHIVE_INELIGIBLE" if archived else "ANALYSIS_RESTORE_INELIGIBLE"
            raise _error(409, code, "Only a verified failed analysis can change visibility.", stage)
        project = session.get(Project, project_id, populate_existing=True, with_for_update=True)
        if project is None or project.owner_user_id != principal.user_id:
            raise _not_found(stage)
        generation = job.execution_generation
        bind_diagnostics(job_id=job.id)
        changed = archived != (reservation.archived_at is not None)
        if changed:
            reservation.archived_at = database_now(session) if archived else None
        snapshot = _lifecycle(reservation, job)
    outcome = ("archived" if archived else "restored") if changed else "visibility_unchanged"
    _record(outcome, f"ANALYSIS_{outcome.upper()}", execution_generation=generation)
    return AnalysisVisibilityResponse(**snapshot.model_dump(), visibility_changed=changed)


def list_workspace(session, *, limit: int, offset: int, visibility: WorkspaceVisibility):
    owner = require_principal().user_id
    reservation = AnalysisReservation
    newest = aliased(reservation)
    latest = select(newest.id).where(newest.project_id == Project.id, newest.user_id == owner).order_by(
        newest.created_at.desc(), newest.id.desc(),
    ).limit(1).correlate(Project).scalar_subquery()
    association = and_(reservation.project_id == Project.id, reservation.user_id == owner)
    if visibility == "active":
        # Preserve one current card per project, even when attempt history contains older rows.
        association = and_(association, reservation.id == latest)
    duplicate = aliased(reservation)
    unique_job = ~exists(select(duplicate.id).where(
        duplicate.id != reservation.id, duplicate.job_id == reservation.job_id,
        duplicate.project_id == Project.id, duplicate.user_id == owner,
    )).correlate(Project, reservation)
    extraction, index = aliased(DispatchOutbox), aliased(DispatchOutbox)
    query = select(Project, reservation, IngestionJob, extraction, index, (reservation.id == latest)).select_from(
        Project,
    ).outerjoin(reservation, association).outerjoin(IngestionJob, and_(
        IngestionJob.id == reservation.job_id, IngestionJob.project_id == Project.id, unique_job,
    )).outerjoin(extraction, extraction.id == IngestionJob.id).outerjoin(
        index, index.id == literal("index:") + IngestionJob.id,
    ).where(Project.owner_user_id == owner)
    if visibility == "archived":
        query = query.where(reservation.archived_at.is_not(None))
    else:
        query = query.where(reservation.archived_at.is_(None))
    if visibility == "history":
        query = query.where(reservation.id.is_not(None))
    rows = session.execute(query.order_by(
        Project.created_at.desc(), Project.id.desc(), reservation.created_at.desc(), reservation.id.desc(),
    ).offset(offset).limit(limit))
    return [
        dict(ProjectRepository.to_record(project),
             analysis=_lifecycle(record, job, ingest, index_job) if record is not None else None,
             is_latest_attempt=is_latest)
        for project, record, job, ingest, index_job, is_latest in rows
    ]

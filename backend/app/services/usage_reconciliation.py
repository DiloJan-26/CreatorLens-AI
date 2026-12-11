"""Flag uncertain work for review. Elapsed time never proves a refundable failure."""
from datetime import datetime,UTC,timedelta
from sqlalchemy import select
from app.db.models.account import ProviderOperation,AnalysisReservation,DispatchOutbox,UsageEvent
from app.db.models.project import Project
from app.db.repositories.job_repository import JobRepository
from app.schemas.ingestion import TERMINAL_JOB_STATUSES
from app.services.account_usage import event, lock_entitlement
from app.services.execution_authority import database_now


def mark_uncertain_operations(session,*,now=None,after_seconds=None,limit=None):
    from app.core.config import get_settings
    settings=get_settings()
    after_seconds=settings.reconciliation_after_seconds if after_seconds is None else max(settings.reconciliation_after_seconds,after_seconds)
    limit=settings.reconciliation_batch_size if limit is None else max(1,min(limit,settings.reconciliation_batch_size))
    now=now or datetime.now(UTC)
    cutoff = now-timedelta(seconds=max(600,after_seconds))
    candidates = session.execute(select(
        ProviderOperation.id, ProviderOperation.user_id,
        ProviderOperation.project_id, ProviderOperation.reservation_id,
    ).where(ProviderOperation.state.in_(["admitted", "running"]),
            ProviderOperation.created_at < cutoff).limit(limit)).all()
    marked = 0
    for operation_id, user_id, project_id, reservation_id in candidates:
        if lock_entitlement(session, user_id, skip_locked=True) is None:
            continue
        job = _lock_linked_job(session, reservation_id)
        operation = session.get(ProviderOperation, operation_id, populate_existing=True,
                                with_for_update={"skip_locked": True})
        if operation is None or operation.state not in {"admitted", "running"}:
            continue
        operation.state="needs_reconciliation"
        if operation.provider_details:
            operation.provider_details=dict(operation.provider_details,settlement="needs_reconciliation",cost_status="unknown_outcome_reserved",estimated_cost_usd=None)
        reservation = _lock_active_reservation(session, reservation_id, user_id, project_id, job)
        if reservation and reservation.state in {"reserved", "processing"}:
            if job and operation.kind in {"extraction", "extraction_metadata"}:
                _fail_stalled_ingestion(session,reservation)
            reservation.state = "needs_reconciliation"
        event(session,operation.user_id,"provider_needs_reconciliation",operation.id,{"reason":"No confirmed outcome within the review interval; no refund or paid replay."})
        marked += 1
    # A crash after the worker claim but before the first provider admission also
    # needs durable review; duplicate outbox delivery must never replay that work.
    claims=session.scalars(select(UsageEvent).where(UsageEvent.kind=="ingestion_claimed",UsageEvent.created_at<cutoff).limit(limit)).all()
    for claim in claims:
        outbox = session.get(DispatchOutbox, claim.reference_id, populate_existing=True)
        if (not outbox or outbox.state != "claimed" or outbox.argument != outbox.id
                or outbox.task_name != "creatorlens.ingest_project"):
            continue
        if lock_entitlement(session, claim.user_id, skip_locked=True) is None:
            continue
        job = _lock_linked_job(session, outbox.reservation_id)
        if not job or job.id != outbox.id or session.get(DispatchOutbox, "index:" + outbox.id):
            continue
        lease = job.lease_expires_at
        if lease is not None and database_now(session) < (lease if lease.tzinfo else lease.replace(tzinfo=UTC)):
            continue
        reservation = _lock_active_reservation(session, outbox.reservation_id, claim.user_id, job.project_id, job)
        if not reservation or reservation.state != "processing":
            continue
        _fail_stalled_ingestion(session,reservation)
        reservation.state="needs_reconciliation"
        event(session,reservation.user_id,"ingestion_needs_reconciliation",outbox.id,{"reason":"Claimed ingestion did not durably hand off to indexing; no automatic replay."})
    return marked


def _lock_linked_job(session, reservation_id):
    reservation = session.get(AnalysisReservation, reservation_id, populate_existing=True)
    if reservation and reservation.job_id:
        return JobRepository(session).get_for_update(reservation.job_id)
    return None


def _lock_active_reservation(session, reservation_id, user_id, project_id, job):
    reservation = session.get(AnalysisReservation, reservation_id, with_for_update=True, populate_existing=True)
    project = session.get(Project, project_id, populate_existing=True)
    if not reservation or not project or project.owner_user_id != user_id:
        return None
    if reservation.user_id != user_id or reservation.project_id != project_id:
        return None
    if reservation.job_id and (
        not job or job.id != reservation.job_id or job.project_id != project_id
        or job.status in TERMINAL_JOB_STATUSES
    ):
        return None
    return reservation


def _fail_stalled_ingestion(session,reservation):
    job = JobRepository(session).fail(reservation.job_id,error_code="NEEDS_RECONCILIATION",error_message="Stalled extraction requires provider/worker review; no automatic paid replay or credit refund.")
    job.lease_expires_at = None

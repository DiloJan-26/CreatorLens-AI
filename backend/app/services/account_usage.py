"""Transactional credit accounting; no refund or external call inside a DB lock."""
from hashlib import sha256
from uuid import uuid4
from sqlalchemy import and_, select, func
from fastapi import HTTPException
from app.db.models.account import AppUser, UserEntitlement, AnalysisReservation, UsageEvent, ProviderOperation, DispatchOutbox, ACTIVE_STATES
from app.db.repositories._utils import utc_now
from app.core.access import owned_project, insert_once
from app.db.models.ingestion_job import IngestionJob
from app.db.models.project import Project
from app.schemas.ingestion import TERMINAL_JOB_STATUSES


def event(session, user_id, kind, reference, details=None):
    insert_once(session,UsageEvent,dict(id=str(uuid4()),user_id=user_id,event_key=kind+":"+reference,kind=kind,reference_id=reference,details=details or {},created_at=utc_now()),"event_key")


def balance(session,user_id):
    entitlement=session.get(UserEntitlement,user_id)
    if entitlement is None: raise HTTPException(403,"Account entitlement is unavailable.")
    return dict(granted=entitlement.granted,completed=entitlement.consumed,reserved=entitlement.reserved,available=entitlement.granted-entitlement.consumed-entitlement.reserved)


def reservation_executions(session, user_id, *, held_only=False, project_id=None, limit=None):
    query = (
        select(AnalysisReservation, IngestionJob.status)
        .outerjoin(Project, and_(Project.id == AnalysisReservation.project_id, Project.owner_user_id == user_id))
        .outerjoin(IngestionJob, and_(
            IngestionJob.id == AnalysisReservation.job_id, IngestionJob.project_id == Project.id,
        ))
        .where(AnalysisReservation.user_id == user_id)
    )
    if held_only:
        query = query.where(AnalysisReservation.state.in_(ACTIVE_STATES))
    if project_id is not None:
        query = query.where(AnalysisReservation.project_id == project_id)
    if limit is not None:
        query = query.order_by(AnalysisReservation.created_at.desc(), AnalysisReservation.id.desc()).limit(limit)
    return session.execute(query.execution_options(populate_existing=True)).all()


def execution_counts(rows):
    return {
        "active_executions": sum(status is not None and status not in TERMINAL_JOB_STATUSES for _, status in rows),
        "unverified_executions": sum(status is None for _, status in rows),
    }


def reservation_disposition(reservation, status):
    held = reservation.state in ACTIVE_STATES
    return {
        "job_id": reservation.job_id,
        "job_status": status,
        "execution_state": "unverified" if status is None else "terminal" if status in TERMINAL_JOB_STATUSES else "active",
        "credit_disposition": "held" if held else "consumed" if reservation.state == "completed" else "released",
        "reconciliation_required": held and (
            reservation.state == "needs_reconciliation" or status is None or status in TERMINAL_JOB_STATUSES
        ),
    }


def validate_idempotency_key(idempotency_key):
    if not idempotency_key or not 8 <= len(idempotency_key) <= 128:
        raise HTTPException(422,"An 8-128 character Idempotency-Key is required.")


def _analysis_fingerprint(project):
    return sha256(f"{project.id}\n{project.content_1_url}\n{project.content_2_url}".encode()).hexdigest()


def existing_reservation(session, user_id, project, idempotency_key):
    existing = session.scalar(select(AnalysisReservation).where(
        AnalysisReservation.user_id == user_id, AnalysisReservation.idempotency_key == idempotency_key,
    ))
    if existing is not None and existing.fingerprint != _analysis_fingerprint(project):
        raise HTTPException(409, "Idempotency key belongs to a different analysis.")
    return existing


def reserve(session,principal,project_id,idempotency_key,*,validate_new=None):
    validate_idempotency_key(idempotency_key)
    project=owned_project(session,project_id,principal)
    entitlement=lock_entitlement(session, principal.user_id)
    if not entitlement: raise HTTPException(403,"No entitlement.")
    existing = existing_reservation(session, principal.user_id, project, idempotency_key)
    if existing is not None:
        return existing,False
    if validate_new is not None:
        validate_new(project)
    from app.core.config import get_settings
    held = reservation_executions(session, principal.user_id, held_only=True)
    counts = execution_counts(held)
    occupied = counts["active_executions"] + counts["unverified_executions"]
    if any(value.project_id == project_id for value, _ in held) or occupied >= get_settings().concurrent_analyses_per_user:
        raise HTTPException(409,"An analysis is already active or the configured concurrent allowance is exhausted. Reopen it or reconcile its status.")
    if entitlement.consumed+entitlement.reserved >= entitlement.granted:
        raise HTTPException(403,{"code":"analysis_limit_reached","message":"Free analysis limit reached"})
    entitlement.reserved+=1
    reservation=AnalysisReservation(id=str(uuid4()),user_id=principal.user_id,project_id=project_id,idempotency_key=idempotency_key,fingerprint=_analysis_fingerprint(project),state="reserved")
    session.add(reservation);session.flush()
    event(session,principal.user_id,"analysis_reserved",reservation.id)
    return reservation,True


def latest_reservation(session, project_id, *, populate_existing=False):
    return session.scalar(
        select(AnalysisReservation).where(AnalysisReservation.project_id == project_id)
        .order_by(AnalysisReservation.created_at.desc()).limit(1)
        .execution_options(populate_existing=populate_existing)
    )


def lock_entitlement(session, user_id, *, skip_locked=False):
    return session.get(
        UserEntitlement, user_id, with_for_update={"skip_locked": skip_locked},
        populate_existing=True,
    )


def lock_job_reservation(session, job, user_id, *, reservation_id=None):
    """Resolve the exact reservation after locking the entitlement and job."""
    reservations = session.scalars(
        select(AnalysisReservation).where(
            AnalysisReservation.job_id == job.id,
            AnalysisReservation.project_id == job.project_id,
            AnalysisReservation.user_id == user_id,
        ).limit(2).with_for_update().execution_options(populate_existing=True)
    ).all()
    if len(reservations) != 1:
        return None
    reservation = reservations[0]
    if reservation_id is not None and reservation.id != reservation_id:
        return None
    return reservation


def settle(session,reservation_id,target,*,completion_mode=None,verified_no_active_work=False):
    reservation=session.get(AnalysisReservation,reservation_id)
    if reservation is None: raise HTTPException(404,"Reservation not found.")
    entitlement=lock_entitlement(session, reservation.user_id)
    session.refresh(reservation, with_for_update=True)
    return settle_locked(session,reservation,entitlement,target,completion_mode=completion_mode,
                         verified_no_active_work=verified_no_active_work)


def settle_locked(session,reservation,entitlement,target,*,completion_mode=None,verified_no_active_work=False):
    """Apply existing settlement policy after the entitlement and reservation are locked."""
    if reservation.state not in ACTIVE_STATES: return reservation
    if target == "needs_reconciliation":
        reservation.state=target
    elif target == "completed":
        if completion_mode not in {"semantic","metrics_only","deterministic"}: raise HTTPException(409,"An explicit completion mode is required.")
        if session.scalar(select(ProviderOperation.id).where(ProviderOperation.reservation_id==reservation.id,ProviderOperation.state.in_(["admitted","running","needs_reconciliation"]))):
            raise HTTPException(409,"Provider work must settle before completion.")
        entitlement.reserved-=1;entitlement.consumed+=1
        reservation.state=target;reservation.completion_mode=completion_mode
    elif target in {"failed","cancelled","expired"}:
        operations=session.scalars(select(ProviderOperation).where(ProviderOperation.reservation_id==reservation.id)).all()
        if not verified_no_active_work or any(op.state in {"admitted","running","needs_reconciliation"} for op in operations):
            raise HTTPException(409,"Work/provider outcomes require reconciliation before releasing a credit.")
        entitlement.reserved-=1;reservation.state=target
    else: raise HTTPException(422,"Invalid settlement.")
    reservation.updated_at=utc_now()
    event(session,reservation.user_id,"analysis_"+target,reservation.id,{"completion_mode":completion_mode})
    session.flush();return reservation


def complete_owned_analysis(session,principal,project_id,metrics_only):
    project=owned_project(session,project_id,principal)
    if lock_entitlement(session, principal.user_id) is None:
        raise HTTPException(403, "No entitlement.")
    reservation=latest_reservation(session, project_id, populate_existing=True)
    if not reservation or reservation.user_id != principal.user_id: raise HTTPException(404,"Reservation not found.")
    if reservation.job_id:
        from app.db.repositories.job_repository import JobRepository
        job=JobRepository(session).get_for_update(reservation.job_id)
        if not job or job.project_id!=project_id or job.status not in {"READY","PARTIAL_READY"}:
            raise HTTPException(409,"Wait for the admitted ingestion job to finish before completing this analysis.")
        reservation=lock_job_reservation(session, job, principal.user_id, reservation_id=reservation.id)
        if reservation is None:
            raise HTTPException(409, "Analysis reservation no longer matches the completed job.")
        if job.execution_deadline_at is not None and reservation.state in {"reserved", "processing"}:
            from app.db.repositories.extraction_receipt_repository import verify_completion
            from app.services.execution_authority import ExecutionClaim, lock_execution_project
            claim = ExecutionClaim(job.id, project_id, reservation.id, principal.user_id, "index",
                                   job.execution_generation, job.extraction_generation)
            project = lock_execution_project(session, claim, "analysis_completion")
            verify_completion(session, claim, job, project, job.status)
    else:
        session.refresh(reservation, with_for_update=True)
    session.refresh(project)
    return complete_reserved_analysis(session, project, reservation, metrics_only)


def complete_reserved_analysis(session, project, reservation, metrics_only):
    """Validate evidence and settle the caller's locked, authorized reservation."""
    if reservation.state not in {"reserved","processing","completed"}:
        raise HTTPException(409,"Unresolved or closed analysis cannot be completed.")
    # Only terminal ingestion plus validated persisted evidence can complete.
    from app.db.models.content_item import ContentItem
    from app.db.repositories.metadata_repository import MetadataRepository
    items=session.scalars(select(ContentItem).where(ContentItem.project_id==project.id)).all()
    if project.status.lower() not in {"ready","partial_ready"} or len(items)!=2 or {item.slot for item in items}!={"content_1","content_2"} or any(item.extraction_status not in {"ready","partial"} for item in items):
        raise HTTPException(409,"Both content items must have usable evidence after ingestion.")
    from math import isfinite
    from app.services.evidence_quality import has_usable_analysis_evidence
    snapshots={item.id:MetadataRepository(session).latest_for_item(item.id) for item in items}
    for item in items:
        snapshot=snapshots[item.id]
        raw=snapshot.raw_payload if snapshot else {}
        if not has_usable_analysis_evidence(item, raw):
            raise HTTPException(409,"Each content needs usable validated transcript evidence or confirmed public views; a partial status alone cannot complete an analysis.")
    # Full completion now uses deterministic evidence; historical modes remain stored.
    # Retain the explicit metrics-only requirement for older clients.
    if metrics_only:
        for item in items:
            raw=snapshots[item.id].raw_payload if snapshots[item.id] else {}
            views=raw.get("views")
            if isinstance(views,bool) or not isinstance(views,(int,float)) or not isfinite(views) or views<0 or int(views)!=views:
                raise HTTPException(409,"Metrics-only completion requires confirmed views for both contents.")
    operations=session.scalars(select(ProviderOperation).where(ProviderOperation.reservation_id==reservation.id)).all()
    if any(op.state in {"admitted","running","needs_reconciliation"} for op in operations):
        raise HTTPException(409,"Provider operations must settle before analysis completion.")
    return settle(session,reservation.id,"completed",completion_mode="metrics_only" if metrics_only else "deterministic")

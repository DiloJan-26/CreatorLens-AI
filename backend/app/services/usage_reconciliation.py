"""Reconcile exact executions and provider operations without refunding monetary exposure."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import logging

from sqlalchemy import and_, func, literal, or_, select
from sqlalchemy.orm import aliased

from app.core.config import get_settings
from app.db.models.account import (
    ACTIVE_STATES, HELD_RESERVATION_PREDICATE,
    AnalysisReservation, DispatchOutbox, ProviderOperation, UsageEvent,
)
from app.db.models.ingestion_job import IngestionJob
from app.db.models.project import Project
from app.db.session import database_session
from app.extraction.accounting import has_operation_event
from app.schemas.ingestion import IngestionJobStatus as Status, TERMINAL_JOB_STATUSES
from app.services.account_usage import event, settle_locked
from app.services.execution_authority import ExecutionClaim, _utc, database_now, end_execution, matching_outbox
from app.services.provider_settlement import (
    CONFLICT_EVENT, EXTERNAL_CLOSED, EXTRACTION_KINDS, OUTCOME_EVENT, UNRESOLVED_STATES, ProviderDecision,
    financial_review_required, flag_uncertain, lock_provider_operation, lock_reservation_scope,
    record_confirmed_outcome, report,
)


@dataclass(frozen=True, slots=True)
class CreditDecision:
    reservation_id: str
    reason: str
    job_id: str | None = None
    changed: bool = False
    review_required: bool = True
    execution_active: bool | None = None
    credits_released: int = 0


def _has_conflict(session, operation):
    return session.scalar(select(UsageEvent.id).where(
        UsageEvent.kind == CONFLICT_EVENT, UsageEvent.reference_id.startswith(operation.id + ":"),
    ).limit(1)) is not None


def _closed_execution(session, job, reservation, *, outboxes=None):
    if (job is None or job.status != Status.FAILED or job.lease_expires_at is not None
            or job.execution_deadline_at is None or job.completed_at is None):
        return False
    if outboxes is None:
        outboxes = session.scalars(select(DispatchOutbox).where(
            DispatchOutbox.reservation_id == reservation.id,
        )).all()
    expected = {
        job.id: "creatorlens.ingest_project", f"index:{job.id}": "creatorlens.index_project",
    }
    return any(row.id == job.id for row in outboxes) and all(
        expected.get(row.id) == row.task_name and row.argument == job.id
        and row.state in {"claimed", "closed", "exhausted"} for row in outboxes
    )


def _settle_no_send(session, operation, job, reservation):
    details = operation.provider_details or {}
    generation = details.get("execution_generation")
    if _has_conflict(session, operation):
        return ProviderDecision(operation.id, "conflict", review_required=True)
    if (operation.state == "safe_failure"
            and details.get("cost_status") == "known_no_request_sent"
            and has_operation_event(session, operation, "extraction_safe_failure")):
        return ProviderDecision(operation.id, "duplicate", review_required=financial_review_required(job, reservation))
    if (operation.kind not in EXTRACTION_KINDS or operation.state != "admitted"
            or details.get("provider") != "supadata"
            or details.get("admission_policy") != "bounded-account-independent-1.0.0"
            or not operation.operation_key or not _closed_execution(session, job, reservation)
            or type(generation) is not int or not 0 < generation <= job.execution_generation
            or not has_operation_event(session, operation, "extraction_admitted")
            or session.scalar(select(UsageEvent.id).where(UsageEvent.event_key.in_((
                f"extraction_started:{operation.id}", f"{OUTCOME_EVENT}:{operation.id}",
            ))).limit(1)) is not None):
        return ProviderDecision(operation.id, "no_send_unverified", review_required=True)
    recorded = record_confirmed_outcome(session, operation, job, "safe_failure", provenance="fenced_supadata_no_send")
    if recorded.decision != "recorded":
        return recorded
    operation.state = "safe_failure"
    operation.provider_details = dict(
        details, settlement="safe_failure", cost_status="known_no_request_sent",
        estimated_cost_usd="0", estimated_quantity=0, known_billable_quantity=0,
    )
    event(session, operation.user_id, "extraction_safe_failure", operation.id, {"provider": "supadata"})
    return ProviderDecision(operation.id, "verified_no_send", True, capacity_released=True,
                            review_required=reservation.state in ACTIVE_STATES)


def reconcile_no_send_operation(operation_id, *, owner_user_id):
    """Close an exact provider operation only with affirmative current dispatch-ledger proof."""
    reservation_id = job_id = None
    try:
        with database_session() as session:
            operation, job, reservation = lock_provider_operation(session, operation_id, owner_user_id=owner_user_id)
            if operation is None:
                return ProviderDecision(operation_id, "identity_unverified", review_required=True)
            reservation_id, job_id = reservation.id, reservation.job_id
            decision = _settle_no_send(session, operation, job, reservation)
    except Exception as exc:
        report("RECONCILIATION_TRANSACTION_FAILED", reservation_id, job_id=job_id,
               operation_id=operation_id, exc=exc, level=logging.ERROR)
        raise
    report(decision.decision.upper(), reservation_id, job_id=job_id, operation_id=operation_id)
    return decision


def _verified_no_send(session, operation):
    details = operation.provider_details or {}
    if _has_conflict(session, operation):
        return False
    if operation.kind in EXTRACTION_KINDS:
        return (operation.state == "safe_failure" and details.get("provider") == "supadata"
                and details.get("cost_status") == "known_no_request_sent"
                and type(details.get("known_billable_quantity")) is int and details["known_billable_quantity"] == 0
                and has_operation_event(session, operation, "extraction_safe_failure"))
    return operation.state == "not_invoked" and has_operation_event(session, operation, "provider_not_invoked")


def failed_credit_ledger(session, reservation, entitlement):
    held = session.scalar(select(func.count()).select_from(AnalysisReservation).where(
        AnalysisReservation.user_id == reservation.user_id, AnalysisReservation.state.in_(ACTIVE_STATES),
    ))
    settled = session.scalar(select(UsageEvent.id).where(
        UsageEvent.reference_id == reservation.id,
        UsageEvent.kind.in_(("analysis_failed", "analysis_cancelled", "analysis_expired", "analysis_completed")),
    ).limit(1))
    return {
        "held": held, "settlement": settled,
        "consistent": (settled is None and 0 < held == entitlement.reserved
                       and entitlement.reserved + entitlement.consumed <= entitlement.granted),
    }


def _credit_decision(session, reservation_id, owner_user_id, *, apply):
    entitlement, job, reservation = lock_reservation_scope(session, reservation_id, owner_user_id=owner_user_id)
    if reservation is None:
        return CreditDecision(reservation_id, "identity_unverified")
    decision = CreditDecision(
        reservation.id, "execution_unverified", reservation.job_id,
        execution_active=None if job is None else job.status not in TERMINAL_JOB_STATUSES,
    )
    if reservation.state not in ACTIVE_STATES:
        return replace(decision, reason="already_closed", review_required=False)
    if not _closed_execution(session, job, reservation):
        return decision
    project = session.get(Project, reservation.project_id, with_for_update=True, populate_existing=True)
    if project is None or project.owner_user_id != owner_user_id:
        return replace(decision, reason="operation_identity_mismatch")
    operations = session.scalars(select(ProviderOperation).where(
        ProviderOperation.reservation_id == reservation.id,
    ).order_by(ProviderOperation.id).with_for_update().execution_options(populate_existing=True)).all()
    if any((row.project_id, row.user_id) != (reservation.project_id, reservation.user_id) for row in operations):
        return replace(decision, reason="operation_identity_mismatch")
    if any(row.state in UNRESOLVED_STATES for row in operations):
        return replace(decision, reason="unresolved_provider_operation")
    verified_ended = any(not _verified_no_send(session, row) for row in operations)
    # Publication and completion protect a credit independently of provider
    # exposure, including zero-request cache hits and verified no-send failures.
    # Apply the existing assessment to every release candidate under these locks.
    from app.services.operator_credit import _snapshot
    review = _snapshot(session, entitlement, job, reservation, project, apply=True)
    if not review["permitted"]:
        return replace(decision, reason=review["reason"])
    if not failed_credit_ledger(session, reservation, entitlement)["consistent"]:
        return replace(decision, reason="financial_ledger_mismatch")
    if not apply:
        return replace(decision, reason="eligible", review_required=False)
    settle_locked(session, reservation, entitlement, "failed", verified_no_active_work=True)
    if verified_ended:
        event(session, reservation.user_id, "automatic_credit_release", reservation.id, {
            "policy": "verified-ended-failure-1", "job_id": job.id,
            "operation_ids": [row.id for row in operations], "monetary_budget_delta_usd": "0",
        })
    return replace(decision, reason="credit_released", changed=True, review_required=False, credits_released=1)


def inspect_failed_reconciliation(reservation_id, *, owner_user_id):
    with database_session() as session:
        return _credit_decision(session, reservation_id, owner_user_id, apply=False)


def reconcile_failed_reservation(reservation_id, *, owner_user_id):
    """Release one eligible analysis credit after revalidating a complete, closed ledger."""
    try:
        with database_session() as session:
            decision = _credit_decision(session, reservation_id, owner_user_id, apply=True)
    except Exception as exc:
        report("RECONCILIATION_TRANSACTION_FAILED", reservation_id, exc=exc, level=logging.ERROR)
        raise
    report(decision.reason.upper(), reservation_id, job_id=decision.job_id)
    return decision


def _expire_extraction(session, job, reservation):
    """Apply T02 fencing to an exact expired extraction under its existing locks."""
    if (job is None or job.status not in {Status.EXTRACTING_METADATA, Status.EXTRACTING_TRANSCRIPT}
            or job.execution_generation < 1 or job.execution_deadline_at is None or job.lease_expires_at is None
            or session.get(DispatchOutbox, f"index:{job.id}", populate_existing=True) is not None):
        return False
    claim = ExecutionClaim(job.id, job.project_id, reservation.id, reservation.user_id,
                           "extraction", job.execution_generation)
    outbox = matching_outbox(session, claim, lock=True)
    if outbox is None or outbox.state != "claimed":
        return False
    if database_now(session) < min(_utc(job.lease_expires_at), _utc(job.execution_deadline_at)):
        report("LIVE_EXECUTION_PROTECTED", reservation.id, job_id=job.id, level=logging.DEBUG)
        return False
    end_execution(session, job, claim, "EXECUTION_EXPIRED")
    return True


def _reconcile_locked_provider(session, operation, job, reservation, cutoff):
    if operation.state not in ("admitted", "running"):
        return ProviderDecision(operation.id, "unchanged", review_required=operation.state == "needs_reconciliation")
    if job is not None and job.status not in TERMINAL_JOB_STATUSES:
        return ProviderDecision(operation.id, "execution_active")
    if operation.kind in EXTRACTION_KINDS and operation.state == "admitted":
        decision = _settle_no_send(session, operation, job, reservation)
        if decision.decision in {"verified_no_send", "conflict"}:
            return decision
    if _utc(operation.created_at) >= cutoff:
        return ProviderDecision(operation.id, "not_due")
    changed = flag_uncertain(session, operation, reservation, event_prefix="provider")
    return ProviderDecision(operation.id, "uncertain", changed, review_required=True)


def reconcile_provider_operation(operation_id, *, owner_user_id, review_seconds):
    """Visit one operation without making an execution-closure decision."""
    with database_session() as session:
        operation, job, reservation = lock_provider_operation(session, operation_id, owner_user_id=owner_user_id)
        if operation is None:
            return ProviderDecision(operation_id, "identity_unverified", review_required=True)
        cutoff = database_now(session) - timedelta(seconds=review_seconds)
        reservation_id, job_id = reservation.id, reservation.job_id
        decision = _reconcile_locked_provider(session, operation, job, reservation, cutoff)
    report(decision.decision.upper(), reservation_id, job_id=job_id, operation_id=operation_id,
           level=logging.INFO if decision.changed else logging.DEBUG)
    return decision


def provider_candidates(session, *, owner_user_id=None, reservation_id=None, after=None, limit, review_seconds):
    op, reservation, job = ProviderOperation, AnalysisReservation, IngestionJob
    cutoff = database_now(session) - timedelta(seconds=review_seconds)
    query = select(op.id, op.user_id, op.reservation_id).join(
        reservation, (op.reservation_id == reservation.id) & (op.user_id == reservation.user_id)
        & (op.project_id == reservation.project_id),
    ).join(Project, (Project.id == reservation.project_id) & (Project.owner_user_id == reservation.user_id)).outerjoin(
        job, (job.id == reservation.job_id) & (job.project_id == reservation.project_id),
    ).where(
        op.state.in_(("admitted", "running")),
        or_(reservation.job_id.is_(None), job.status.in_(TERMINAL_JOB_STATUSES)),
        or_(op.created_at < cutoff, and_(op.state == "admitted", op.kind.in_(EXTRACTION_KINDS),
                                        op.operation_key.is_not(None), job.status == Status.FAILED,
                                        job.lease_expires_at.is_(None), job.execution_deadline_at.is_not(None))),
    )
    if owner_user_id is not None:
        query = query.where(op.user_id == owner_user_id)
    if reservation_id is not None:
        query = query.where(op.reservation_id == reservation_id)
    if after is not None:
        query = query.where(op.id > after)
    return session.execute(query.order_by(op.id).limit(limit)).all()


def credit_candidates(session, *, owner_user_id=None, reservation_id=None, after=None, limit):
    reservation, job, op = AnalysisReservation, IngestionJob, ProviderOperation
    ingress = aliased(DispatchOutbox)
    outbox = DispatchOutbox
    accepted = ("claimed", "closed", "exhausted")
    valid_outbox = (
        ((outbox.id == job.id) & (outbox.task_name == "creatorlens.ingest_project"))
        | ((outbox.id == literal("index:") + job.id) & (outbox.task_name == "creatorlens.index_project"))
    ) & (outbox.argument == job.id) & outbox.state.in_(accepted)
    query = select(reservation.id, reservation.user_id, reservation.id.label("reservation_id")).join(
        job, (job.id == reservation.job_id) & (job.project_id == reservation.project_id),
    ).join(Project, (Project.id == reservation.project_id) & (Project.owner_user_id == reservation.user_id)).where(
        HELD_RESERVATION_PREDICATE, job.status == Status.FAILED, job.lease_expires_at.is_(None),
        job.execution_deadline_at.is_not(None), job.completed_at.is_not(None),
        select(ingress.id).where(ingress.reservation_id == reservation.id, ingress.id == job.id).exists(),
        ~select(outbox.id).where(outbox.reservation_id == reservation.id, ~valid_outbox).exists(),
        ~select(op.id).where(op.reservation_id == reservation.id, or_(
            op.user_id != reservation.user_id, op.project_id != reservation.project_id,
            op.state.not_in(("safe_failure", "not_invoked", "completed", "unavailable", EXTERNAL_CLOSED)),
        )).exists(),
    )
    if owner_user_id is not None:
        query = query.where(reservation.user_id == owner_user_id)
    if reservation_id is not None:
        query = query.where(reservation.id == reservation_id)
    if after is not None:
        query = query.where(reservation.id > after)
    return session.execute(query.order_by(reservation.id).limit(limit)).all()


def mark_uncertain_operations(session, *, now=None, after_seconds=None, limit=None):
    """Compatibility batch for explicit callers. Maintenance uses exact isolated decisions."""
    settings = get_settings()
    after_seconds = max(settings.reconciliation_after_seconds, after_seconds or 0)
    limit = settings.reconciliation_batch_size if limit is None else max(1, min(limit, settings.reconciliation_batch_size))
    cutoff = (now or datetime.now(UTC)) - timedelta(seconds=max(600, after_seconds))
    candidates = session.execute(select(
        ProviderOperation.id, ProviderOperation.user_id, ProviderOperation.project_id,
        ProviderOperation.reservation_id, ProviderOperation.kind,
    ).where(ProviderOperation.state.in_(("admitted", "running")), ProviderOperation.created_at < cutoff).limit(limit)).all()

    marked = 0
    for operation_id, owner, project_id, reservation_id, kind in candidates:
        _, job, reservation = lock_reservation_scope(
            session, reservation_id, owner_user_id=owner, skip_locked=True, system=True,
        )
        if reservation is None or reservation.project_id != project_id:
            continue
        # The entitlement lock serializes dispatch, outcomes, job completion and this scan.
        operation = session.get(ProviderOperation, operation_id, populate_existing=True)
        if (operation is None or operation.state not in ("admitted", "running")
                or (operation.user_id, operation.project_id, operation.reservation_id, operation.kind)
                != (owner, project_id, reservation_id, kind)):
            continue
        if job and job.status not in TERMINAL_JOB_STATUSES:
            if kind not in EXTRACTION_KINDS or not _expire_extraction(session, job, reservation):
                continue
        operation = session.get(ProviderOperation, operation_id, with_for_update=True, populate_existing=True)
        marked += _reconcile_locked_provider(session, operation, job, reservation, cutoff).changed

    claims = session.scalars(select(UsageEvent).where(
        UsageEvent.kind == "ingestion_claimed", UsageEvent.created_at < cutoff,
    ).limit(limit)).all()
    for claim in claims:
        outbox = session.get(DispatchOutbox, claim.reference_id, populate_existing=True)
        if not outbox or outbox.state != "claimed":
            continue
        _, job, reservation = lock_reservation_scope(
            session, outbox.reservation_id, owner_user_id=claim.user_id, skip_locked=True, system=True,
        )
        if (reservation is None or reservation.state != "processing" or job is None
                or job.id != claim.reference_id or not _expire_extraction(session, job, reservation)):
            continue
        reservation.state = "needs_reconciliation"
        event(session, reservation.user_id, "ingestion_needs_reconciliation", job.id)
    return marked

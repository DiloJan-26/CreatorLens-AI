"""Exact, serialized settlement of existing provider operations."""

from dataclasses import dataclass, replace
import logging

from sqlalchemy import select

from app.core.access import current_principal
from app.core.failures import Failure
from app.core.logging import report_failure
from app.db.models.account import ACTIVE_STATES, AnalysisReservation, ProviderOperation, UsageEvent
from app.db.models.project import Project
from app.db.repositories.job_repository import JobRepository
from app.schemas.ingestion import TERMINAL_JOB_STATUSES
from app.services.account_usage import event, lock_entitlement, lock_job_reservation
from app.services.hash_service import hash_payload


EXTRACTION_KINDS = ("extraction", "extraction_metadata")
UNRESOLVED_STATES = ("admitted", "running", "needs_reconciliation")
OPEN_FOR_REVIEW = ("reserved", "processing")
OUTCOME_EVENT = "provider_confirmed_outcome"
CONFLICT_EVENT = "provider_outcome_conflict"
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ProviderDecision:
    operation_id: str
    decision: str
    changed: bool = False
    capacity_released: bool = False
    review_required: bool = False
    response_accepted: bool = False


def financial_review_required(job, reservation):
    return (reservation.state == "needs_reconciliation"
            or (reservation.state in ACTIVE_STATES and job is not None and job.status in TERMINAL_JOB_STATUSES))


def report(code, reservation_id, *, job_id=None, operation_id=None, level=logging.INFO, exc=None):
    report_failure(
        logger, "settlement." + code.lower(),
        Failure(code, "accounting", "reconciliation", "Financial reconciliation evaluated."),
        exc, level=level, job_id=job_id, reservation_id=reservation_id, provider_operation_id=operation_id,
    )


def lock_reservation_scope(session, reservation_id, *, owner_user_id=None, skip_locked=False, system=False):
    """Entitlement, optional job and exact reservation, before any provider row."""
    owner = session.scalar(select(AnalysisReservation.user_id).where(AnalysisReservation.id == reservation_id))
    principal = current_principal.get()
    if (owner is None or (owner_user_id is not None and owner != owner_user_id)
            or (not system and principal is not None and owner != principal.user_id)):
        return None, None, None
    entitlement = lock_entitlement(session, owner, skip_locked=skip_locked)
    if entitlement is None:
        return None, None, None
    row = session.get(AnalysisReservation, reservation_id, populate_existing=True)
    if row is None or row.user_id != owner:
        return None, None, None
    project = session.get(Project, row.project_id, populate_existing=True)
    if project is None or project.owner_user_id != owner:
        return None, None, None
    if row.job_id is None:
        row = session.get(AnalysisReservation, reservation_id, with_for_update=True, populate_existing=True)
        if row is None or (row.user_id, row.project_id, row.job_id) != (owner, project.id, None):
            return None, None, None
        return entitlement, None, row
    job = JobRepository(session).get_for_update(row.job_id)
    if job is None or job.project_id != project.id:
        return None, None, None
    exact = lock_job_reservation(session, job, owner, reservation_id=reservation_id)
    return (entitlement, job, exact) if exact is not None else (None, None, None)


def lock_provider_operation(session, operation_id, *, owner_user_id=None):
    identity = session.execute(select(
        ProviderOperation.reservation_id, ProviderOperation.user_id, ProviderOperation.project_id,
    ).where(ProviderOperation.id == operation_id)).one_or_none()
    if identity is None:
        return None, None, None
    reservation_id, owner, project_id = identity
    if owner_user_id is not None and owner != owner_user_id:
        return None, None, None
    _, job, reservation = lock_reservation_scope(
        session, reservation_id, owner_user_id=owner,
    )
    if reservation is None or reservation.project_id != project_id:
        return None, None, None
    operation = session.get(ProviderOperation, operation_id, with_for_update=True, populate_existing=True)
    if operation is None or (operation.reservation_id, operation.user_id, operation.project_id) != tuple(identity):
        return None, None, None
    return operation, job, reservation


def flag_uncertain(session, operation, reservation, *, event_prefix):
    if operation.state not in ("admitted", "running"):
        return False
    operation.state = "needs_reconciliation"
    if operation.kind in EXTRACTION_KINDS and operation.provider_details:
        operation.provider_details = dict(
            operation.provider_details, settlement="needs_reconciliation",
            cost_status="unknown_outcome_reserved", estimated_cost_usd=None,
        )
    if reservation.state in OPEN_FOR_REVIEW:
        reservation.state = "needs_reconciliation"
    event(session, operation.user_id, event_prefix + "_needs_reconciliation", operation.id)
    return True


def record_confirmed_outcome(session, operation, job, outcome, *, provenance, response_status=None, verified_duration=None):
    """Record canonical evidence, or an immutable conflict, under the operation lock."""
    no_send = outcome in {"safe_failure", "not_invoked"}
    facts = {
        "operation_id": operation.id, "job_id": job.id if job else None,
        "reservation_id": operation.reservation_id, "project_id": operation.project_id,
        "attempt": operation.attempt, "outcome": outcome, "provenance": provenance,
        "dispatch": "not_sent" if no_send else "sent", "response_received": not no_send,
        "response_status": response_status, "known_billable_quantity": 0 if no_send else None,
        "actual_billed_cost_usd": 0 if no_send else None, "verified_duration_seconds": verified_duration,
    }
    previous = session.scalar(select(UsageEvent).where(UsageEvent.event_key == f"{OUTCOME_EVENT}:{operation.id}"))
    stored = operation.provider_details or {}
    historical_conflict = operation.state not in UNRESOLVED_STATES and (
        operation.state != outcome or (
            stored.get("response_status") is not None and response_status is not None
            and stored["response_status"] != response_status
        )
    )
    if previous is not None and previous.details == facts:
        report("DUPLICATE_PROVIDER_SETTLEMENT", operation.reservation_id, job_id=facts["job_id"],
               operation_id=operation.id, level=logging.DEBUG)
        return ProviderDecision(operation.id, "duplicate")
    if previous is not None or historical_conflict:
        reference = f"{operation.id}:{hash_payload(facts)}"
        key = f"{CONFLICT_EVENT}:{reference}"
        exists = session.scalar(select(UsageEvent.id).where(UsageEvent.event_key == key))
        if exists is None:
            event(session, operation.user_id, CONFLICT_EVENT, reference, facts)
            report("PROVIDER_EVIDENCE_CONFLICT", operation.reservation_id, job_id=facts["job_id"],
                   operation_id=operation.id, level=logging.WARNING)
        return ProviderDecision(operation.id, "conflict", exists is None, review_required=True)
    event(session, operation.user_id, OUTCOME_EVENT, operation.id, facts)
    return ProviderDecision(operation.id, "recorded", True)


def settle_general_operation(session, operation_id, *, known_response, known_not_invoked=False):
    if known_response and known_not_invoked:
        raise ValueError("A provider response and a no-send outcome are mutually exclusive.")
    operation, job, reservation = lock_provider_operation(session, operation_id)
    if operation is None or operation.kind in EXTRACTION_KINDS:
        report("SETTLEMENT_IDENTITY_UNVERIFIED", None, operation_id=operation_id, level=logging.WARNING)
        return ProviderDecision(operation_id, "identity_unverified", review_required=True)
    if not known_response and not known_not_invoked:
        changed = flag_uncertain(session, operation, reservation, event_prefix="provider")
        return ProviderDecision(operation_id, "uncertain" if changed else "unchanged", changed,
                                review_required=(operation.state == "needs_reconciliation"
                                                 or financial_review_required(job, reservation)))
    outcome = "not_invoked" if known_not_invoked else "completed"
    decision = record_confirmed_outcome(session, operation, job, outcome, provenance="general_provider_adapter")
    decision = replace(decision, review_required=decision.review_required or financial_review_required(job, reservation))
    if decision.decision != "recorded" or operation.state not in {"admitted", "needs_reconciliation"}:
        return decision
    if operation.state == "needs_reconciliation":
        report("LATE_PROVIDER_OUTCOME_RECORDED", reservation.id, job_id=job.id if job else None,
               operation_id=operation.id)
    operation.state = outcome
    event(session, operation.user_id, "provider_" + outcome, operation.id)
    return decision

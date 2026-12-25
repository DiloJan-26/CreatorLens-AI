"""Inspect and resolve one failed-analysis credit under the accepted ledger rules."""

from decimal import Decimal, InvalidOperation

from sqlalchemy import func, select

from app.db.models.account import AnalysisReservation, DispatchOutbox, ProviderOperation, UsageEvent, UserEntitlement
from app.db.models.evidence_chunk import EvidenceChunk
from app.db.models.extraction_receipt import ExtractionReceipt
from app.db.models.ingestion_job import IngestionJob
from app.db.models.project import Project
from app.db.session import database_session
from app.schemas.ingestion import TERMINAL_JOB_STATUSES
from app.services.account_usage import event, settle_locked
from app.services.execution_authority import _utc, database_now, execution_publication_id
from app.services.hash_service import hash_payload
from app.services.operator_access import OperatorDenied, canonical_id, diagnostic, require_fresh
from app.services.provider_settlement import (
    EXTRACTION_KINDS, OUTCOME_EVENT, UNRESOLVED_STATES, external_resolution, lock_reservation_scope,
)
from app.services.usage_reconciliation import _closed_execution, _has_conflict, _verified_no_send, failed_credit_ledger


ACTION = "release_failed_credit"
REASON = "durable_ledger_reviewed"
AUDIT_KIND = "operator_credit_release"
MAX_OPERATIONS = 64


def _target(reservation_id, owner_id):
    return {"reservation_id": canonical_id(reservation_id), "owner_id": canonical_id(owner_id)}


def _audit(session, reservation_id):
    return session.scalar(select(UsageEvent).where(UsageEvent.event_key == f"{AUDIT_KIND}:{reservation_id}"))


def _scope(session, target, *, apply):
    reservation_id, owner_id = target["reservation_id"], target["owner_id"]
    if apply:
        entitlement, job, reservation = lock_reservation_scope(session, reservation_id, owner_user_id=owner_id)
    else:
        reservation = session.scalar(select(AnalysisReservation).where(
            AnalysisReservation.id == reservation_id, AnalysisReservation.user_id == owner_id,
        ))
        entitlement = session.get(UserEntitlement, owner_id) if reservation else None
        job = session.get(IngestionJob, reservation.job_id) if reservation and reservation.job_id else None
    if reservation is None or entitlement is None:
        raise OperatorDenied("RESERVATION_IDENTITY_UNVERIFIED")
    project = session.get(Project, reservation.project_id, with_for_update=apply, populate_existing=True)
    if project is None or project.owner_user_id != owner_id or (job and job.project_id != project.id):
        raise OperatorDenied("RESERVATION_IDENTITY_UNVERIFIED")
    if not apply and job is not None and len(session.scalars(select(AnalysisReservation.id).where(
        AnalysisReservation.job_id == job.id, AnalysisReservation.project_id == project.id,
        AnalysisReservation.user_id == owner_id,
    ).limit(2)).all()) != 1:
        raise OperatorDenied("RESERVATION_IDENTITY_UNVERIFIED")
    return entitlement, job, reservation, project


def _money(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    if len(str(value)) > 64:
        return None
    try:
        amount = Decimal(str(value))
        return str(amount) if amount.is_finite() and amount >= 0 else None
    except InvalidOperation:
        return None


def _event_set(session, row, extraction):
    kinds = ("extraction_admitted", "extraction_started", "extraction_" + row.state) if extraction else (
        "provider_admitted", "provider_" + row.state,
    )
    return {item.kind: item for item in session.scalars(select(UsageEvent).where(
        UsageEvent.user_id == row.user_id, UsageEvent.reference_id == row.id,
        UsageEvent.event_key.in_([f"{kind}:{row.id}" for kind in (*kinds, OUTCOME_EVENT)]),
    )).all()}


def _ended_evidence(operation, job, evidence, extraction):
    record = evidence.get(OUTCOME_EVENT)
    if record is None or operation.state not in ("completed", "unavailable") or job is None:
        return False
    facts = record.details or {}
    expected = {"operation_id": operation.id, "job_id": job.id, "reservation_id": operation.reservation_id,
                "project_id": operation.project_id, "attempt": operation.attempt,
                "provenance": "supadata_adapter" if extraction else "general_provider_adapter",
                "outcome": operation.state, "dispatch": "sent", "response_received": True}
    if any(facts.get(key) != value for key, value in expected.items()):
        return False
    if not extraction:
        return operation.state == "completed" and {"provider_admitted", "provider_completed"} <= evidence.keys()
    details = operation.provider_details or {}
    generation = details.get("execution_generation")
    status = facts.get("response_status")
    ended_statuses = {200, 206} if operation.state == "completed" else {200, 206, 400, 401, 402, 403, 404, 429}
    terminal = evidence.get("extraction_" + operation.state)
    return (
        details.get("provider") == "supadata" and type(generation) is int
        and 0 < generation <= job.execution_generation and type(status) is int and status in ended_statuses
        and status == details.get("response_status") and terminal is not None
        and terminal.details.get("response_status") == status
        and {"extraction_admitted", "extraction_started"} <= evidence.keys()
    )


def _provider_state(session, operation, job, reservation):
    extraction = operation.kind in EXTRACTION_KINDS
    evidence = _event_set(session, operation, extraction)
    details = operation.provider_details or {}
    certainty = "unverified"
    if (operation.project_id, operation.user_id) != (reservation.project_id, reservation.user_id):
        certainty = "identity_mismatch"
    elif _has_conflict(session, operation):
        certainty = "conflicting_evidence"
    elif operation.state in UNRESOLVED_STATES:
        certainty = "unresolved"
    elif _verified_no_send(session, operation):
        certainty = "verified_no_send"
    elif _ended_evidence(operation, job, evidence, extraction):
        certainty = "confirmed_ended"
    elif (review := external_resolution(session, operation, job)) is not None:
        certainty = "externally_verified_closed"
        evidence[review.kind] = review
    units = details.get("known_billable_quantity")
    status = details.get("response_status")
    cost_status = details.get("cost_status")
    return {
        "id": operation.id, "kind": operation.kind, "slot": operation.slot, "attempt": operation.attempt,
        "state": operation.state, "certainty": certainty, "extraction": extraction,
        "dispatch_recorded": "extraction_started" in evidence or certainty == "confirmed_ended",
        "response_confirmed": certainty == "confirmed_ended",
        "response_status": status if type(status) is int else None,
        "known_billable_quantity": units if type(units) is int and units >= 0 else None,
        "cost_status": cost_status if cost_status in (
            "pricing_unavailable", "ended_cost_unconfirmed", "known_no_request_sent",
            "unknown_outcome_reserved", "bounded_prepaid_estimate",
        ) else None,
        "actual_billed_cost_usd": _money(details.get("actual_billed_cost_usd")),
        "admitted_ceiling_usd": str(operation.ceiling_usd),
        "recorded_quantity": operation.reserved_quantity,
        "evidence_ids": {name: row.id for name, row in evidence.items()},
    }


def _snapshot(session, entitlement, job, reservation, project, *, apply):
    outboxes = session.scalars(select(DispatchOutbox).where(
        DispatchOutbox.reservation_id == reservation.id,
    ).order_by(DispatchOutbox.id).limit(3)).all()
    operation_query = select(ProviderOperation).where(ProviderOperation.reservation_id == reservation.id).order_by(
        ProviderOperation.id,
    ).limit(MAX_OPERATIONS + 1)
    if apply:
        operation_query = operation_query.with_for_update().execution_options(populate_existing=True)
    operations = session.scalars(operation_query).all()
    providers = [_provider_state(session, row, job, reservation) for row in operations[:MAX_OPERATIONS]]
    receipts = [] if job is None else session.scalars(select(ExtractionReceipt).where(
        ExtractionReceipt.job_id == job.id,
    ).order_by(ExtractionReceipt.slot).limit(3)).all()
    linked = list(session.execute(select(
        EvidenceChunk.publication_id, func.count(EvidenceChunk.id), func.count(EvidenceChunk.qdrant_point_id),
    ).where(EvidenceChunk.project_id == project.id).group_by(
        EvidenceChunk.publication_id,
    ).order_by(EvidenceChunk.publication_id).limit(129)))
    ledger = failed_credit_ledger(session, reservation, entitlement)
    from app.services.legacy_reconciliation import recorded_closure
    legacy = recorded_closure(session, reservation, job, project)
    if legacy is not None:
        providers = [dict(row, certainty="verified_legacy_closed", response_confirmed=True) for row in providers]
    accepted_certainties = {"verified_no_send", "confirmed_ended", "verified_legacy_closed",
                            "externally_verified_closed"}
    known_namespaces = (
        {execution_publication_id(job.id, generation) for generation in range(1, job.execution_generation + 1)}
        if job is not None and 0 <= job.execution_generation <= 128 else set()
    )
    publication_conflict = (
        len(linked) > 128 or (job is not None and job.execution_generation > 128)
        or any(point_count and (namespace in known_namespaces or namespace is None)
               for namespace, _, point_count in linked)
    )
    if reservation.state not in ("reserved", "processing", "needs_reconciliation"):
        reason = "reservation_not_held"
    elif reservation.completion_mode is not None or (job and job.index_publication_digest) or publication_conflict:
        reason = "publication_or_completion_protected"
    elif legacy is None and not _closed_execution(session, job, reservation, outboxes=outboxes):
        reason = "execution_not_proven_closed"
    elif len({row.execution_generation for row in receipts}) > 1 or any(
        row.reservation_id != reservation.id or row.slot not in {"content_1", "content_2"}
        or not 0 < row.execution_generation <= job.execution_generation
        or (job.extraction_generation is not None and row.execution_generation != job.extraction_generation)
        for row in receipts
    ):
        reason = "receipt_identity_unverified"
    elif len(operations) > MAX_OPERATIONS or any(
        row["certainty"] not in accepted_certainties for row in providers
    ):
        reason = "provider_evidence_insufficient"
    elif not ledger["consistent"]:
        reason = "financial_ledger_mismatch"
    else:
        reason = "eligible"
    review = {
        "job_id": reservation.job_id, "job_status": job.status if job else None,
        "job_error_code": job.error_code if job else None,
        "execution_generation": job.execution_generation if job else None,
        "execution_active": (job.status not in TERMINAL_JOB_STATUSES or job.lease_expires_at is not None) if job else None,
        "lease_expires_at": _utc(job.lease_expires_at).isoformat() if job and job.lease_expires_at else None,
        "execution_deadline_at": _utc(job.execution_deadline_at).isoformat() if job and job.execution_deadline_at else None,
        "completed_at": _utc(job.completed_at).isoformat() if job and job.completed_at else None,
        "reservation_id": reservation.id, "owner_id": reservation.user_id, "project_id": project.id,
        "reservation_state": reservation.state, "completion_mode": reservation.completion_mode,
        "entitlement": {"granted": entitlement.granted, "reserved": entitlement.reserved,
                        "consumed": entitlement.consumed,
                        "available": entitlement.granted - entitlement.reserved - entitlement.consumed},
        "outbox": [{"id": row.id, "task": row.task_name, "argument": row.argument,
                    "state": row.state, "attempts": row.attempts} for row in outboxes],
        "receipts": [{"slot": row.slot, "snapshot_id": row.snapshot_id, "reservation_id": row.reservation_id,
                      "generation": row.execution_generation, "fingerprint": row.source_fingerprint} for row in receipts],
        "publication_digest": job.index_publication_digest if job else None,
        "publication_links": [list(row) for row in linked],
        "providers": providers, "ledger": ledger,
        "extraction_capacity_occupied": sum(row["extraction"] and row["state"] in UNRESOLVED_STATES for row in providers),
        "remaining_exposure": "provider_outcome_unverified" if len(operations) > MAX_OPERATIONS or any(
            row["certainty"] not in accepted_certainties for row in providers
        ) else "actual_cost_unconfirmed" if any(
            (row["response_confirmed"] or row["certainty"] == "externally_verified_closed")
            and row["actual_billed_cost_usd"] is None for row in providers
        ) else "no_unresolved_provider_outcome",
    }
    return {"action": ACTION, "permitted": reason == "eligible", "reason": reason, "state": review,
            "expected_credit_delta": int(reason == "eligible"), "provider_capacity_delta": 0,
            "provider_unit_delta": 0, "monetary_budget_delta_usd": "0"}


def preview_credit(operator, reservation_id, owner_id):
    target = _target(reservation_id, owner_id)
    with database_session() as session:
        operator.authorize(session)
        result = _snapshot(session, *_scope(session, target, apply=False), apply=False)
        prior = _audit(session, reservation_id)
        result["existing_operator_audit_id"] = prior.id if prior else None
        if prior:
            result.update(permitted=False, reason="already_applied", expected_credit_delta=0)
        fingerprint = hash_payload(result)
        result["fingerprint"] = fingerprint
        if result["permitted"]:
            result.update(operator.issue(ACTION, target, fingerprint, database_now(session)))
    diagnostic("CREDIT_PREVIEW_GENERATED", operator_id=operator.principal.user_id, reservation_id=reservation_id,
               job_id=result["state"]["job_id"])
    return result


def apply_credit(operator, reservation_id, owner_id, token, *, action, confirmation, reason):
    target = _target(reservation_id, owner_id)
    if (action, confirmation, reason) != (ACTION, ACTION, REASON):
        raise OperatorDenied("CREDIT_CONFIRMATION_REQUIRED")
    ticket = operator.ticket(token, ACTION, target)
    with database_session() as session:
        operator.authorize(session)
        entitlement, job, reservation, project = _scope(session, target, apply=True)
        operator.authorize(session)
        prior = _audit(session, reservation_id)
        if prior:
            if prior.details.get("request_id") != ticket["id"] or prior.details.get("operator_id") != operator.principal.user_id:
                raise OperatorDenied("CONFLICTING_CREDIT_SETTLEMENT")
            result = dict(prior.details["resolution"], audit_id=prior.id, credit_delta=0, replayed=True)
        else:
            require_fresh(session, ticket)
            snapshot = _snapshot(session, entitlement, job, reservation, project, apply=True)
            snapshot["existing_operator_audit_id"] = None
            if hash_payload(snapshot) != ticket["fingerprint"]:
                raise OperatorDenied("STALE_PREVIEW")
            if not snapshot["permitted"]:
                raise OperatorDenied("CREDIT_RELEASE_DENIED")
            operator.authorize(session)
            require_fresh(session, ticket)
            previous = reservation.state
            settle_locked(session, reservation, entitlement, "failed", verified_no_active_work=True)
            resolution = {
                "action": ACTION, "reservation_id": reservation.id, "job_id": job.id, "project_id": project.id,
                "owner_id": owner_id, "previous_disposition": previous, "disposition": reservation.state,
                "credit_delta": 1, "available": entitlement.granted - entitlement.reserved - entitlement.consumed,
                "reserved": entitlement.reserved, "consumed": entitlement.consumed,
                "remaining_exposure": snapshot["state"]["remaining_exposure"],
                "provider_unit_delta": 0, "provider_capacity_delta": 0, "monetary_budget_delta_usd": "0",
            }
            event(session, owner_id, AUDIT_KIND, reservation_id, {
                "operator_id": operator.principal.user_id, "reason": reason, "request_id": ticket["id"],
                "fingerprint": ticket["fingerprint"], "provider_evidence": [
                    {"operation_id": row["id"], "evidence_ids": row["evidence_ids"]}
                    for row in snapshot["state"]["providers"]
                ], "resolution": resolution,
            })
            audit = _audit(session, reservation_id)
            if audit is None or audit.details.get("request_id") != ticket["id"]:
                raise OperatorDenied("CREDIT_AUDIT_NOT_DURABLE")
            result = dict(resolution, audit_id=audit.id, replayed=False)
    diagnostic("CREDIT_ALREADY_APPLIED" if result["replayed"] else "CREDIT_RESOLUTION_COMMITTED",
               operator_id=operator.principal.user_id, reservation_id=reservation_id, job_id=result["job_id"],
               project_id=result["project_id"], operator_audit_id=result["audit_id"])
    return result

"""One owner-scoped extraction authorization for verified historical exposure."""

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select

from app.db.models.account import AnalysisReservation, BudgetAccount, DispatchOutbox, ProviderOperation, UsageEvent
from app.db.models.evidence_chunk import EvidenceChunk
from app.db.models.extraction_receipt import ExtractionReceipt
from app.db.models.ingestion_job import IngestionJob
from app.db.models.project import Project
from app.db.repositories.extraction_receipt_repository import verify_receipt
from app.db.session import database_session
from app.extraction.accounting import historical_source_blocked, historical_source_denial, historical_source_query
from app.extraction.policy import ExtractionSafetyError, SLOTS, input_url, source_key
from app.services.account_usage import event, lock_entitlement
from app.services.execution_authority import ExecutionClaim, ExecutionRejected, _utc, database_now
from app.services.hash_service import hash_payload
from app.services.operator_access import OperatorDenied, canonical_id, diagnostic, require_fresh
from app.services.operator_credit import MAX_OPERATIONS, _provider_state
from app.services.provider_settlement import EXTRACTION_KINDS, OUTCOME_EVENT, UNRESOLVED_STATES, operation_event
from app.services.usage_reconciliation import _closed_execution, _has_conflict, _verified_no_send


ACTION = "authorize_source_recovery"
UNCERTAIN_ACTION = "accept_uncertain_source_risk"
UNCERTAIN_GRANT_LIFETIME = timedelta(hours=1)
GRANTED = "source_recovery_granted"
BOUND = "source_recovery_bound"
DISPATCHED = "source_recovery_dispatched"


def source_blocked(session, owner_id, key, *, reservation_id=None):
    """One evidence policy shared by early admission and the worker dispatch fence."""
    from app.core.config import get_settings
    from app.services.legacy_reconciliation import recorded_closure

    query = historical_source_query(owner_id, key, reservation_id=reservation_id, blocking_only=False)
    rows = session.execute(query.order_by(ProviderOperation.id).limit(MAX_OPERATIONS + 1)
                           .execution_options(populate_existing=True)).all()
    if len(rows) > MAX_OPERATIONS:
        return True
    executions, legacy_closures = {}, {}
    for operation, reservation in rows:
        job = session.get(IngestionJob, reservation.job_id, populate_existing=True) if reservation.job_id else None
        project = session.get(Project, reservation.project_id, populate_existing=True)
        if (job is None or project is None or project.owner_user_id != owner_id or reservation.user_id != owner_id
                or (operation.user_id, operation.project_id, job.project_id) != (owner_id, project.id, project.id)
                or job.status not in {"FAILED", "READY", "PARTIAL_READY"} or job.lease_expires_at is not None
                or _has_conflict(session, operation) or operation.state in UNRESOLVED_STATES):
            return True
        if reservation.id not in executions:
            legacy = recorded_closure(session, reservation, job, project)
            legacy_closures[reservation.id] = legacy is not None
            if legacy is not None:
                executions[reservation.id] = True
            elif reservation.state == "completed" and job.status in {"READY", "PARTIAL_READY"}:
                executions[reservation.id] = job.execution_deadline_at is not None and job.execution_generation > 0
            else:
                executions[reservation.id] = _execution_evidence(session, reservation, owner_id, protect_publication=False)[3] is None
        if not executions[reservation.id]:
            return True
        if legacy_closures[reservation.id]:
            continue
        certainty = _provider_state(session, operation, job, reservation)["certainty"]
        if (certainty not in {"verified_no_send", "confirmed_ended", "externally_verified_closed"}
                or not _matching_historical_source(operation, project, owner_id, key, get_settings())):
            return True
    return False


def _closed_evidence(session, reservation, job, project, *, protect_publication=True, uncertain_operation=None):
    outboxes = session.scalars(select(DispatchOutbox).where(
        DispatchOutbox.reservation_id == reservation.id,
    ).order_by(DispatchOutbox.id).limit(3).execution_options(populate_existing=True)).all()
    details = {
        "job_id": job.id, "project_id": project.id, "generation": job.execution_generation,
        "deadline": _utc(job.execution_deadline_at).isoformat() if job.execution_deadline_at else None,
        "completed_at": _utc(job.completed_at).isoformat() if job.completed_at else None,
        "outboxes": [(row.id, row.state) for row in outboxes], "receipts": [],
    }
    if job.execution_generation < 1 or not _closed_execution(session, job, reservation, outboxes=outboxes):
        return job, project, details, "historical_execution_not_verified_closed"
    if protect_publication and (reservation.completion_mode or job.index_publication_digest or session.scalar(select(EvidenceChunk.id).where(
        EvidenceChunk.project_id == project.id, EvidenceChunk.qdrant_point_id.is_not(None),
    ).limit(1)) is not None):
        return job, project, details, "historical_publication_protected"
    operations = session.scalars(select(ProviderOperation).where(
        ProviderOperation.reservation_id == reservation.id,
    ).order_by(ProviderOperation.id).limit(MAX_OPERATIONS + 1).execution_options(populate_existing=True)).all()
    if len(operations) > MAX_OPERATIONS or any(
        (row.user_id, row.project_id) != (reservation.user_id, project.id)
        or (row.state in UNRESOLVED_STATES and row.id != uncertain_operation)
        or _has_conflict(session, row) for row in operations
    ):
        return job, project, details, "historical_reservation_provider_review"
    details["provider_states"] = [(row.id, row.state) for row in operations]
    receipts = session.scalars(select(ExtractionReceipt).where(
        ExtractionReceipt.job_id == job.id,
    ).order_by(ExtractionReceipt.slot).limit(3).execution_options(populate_existing=True)).all()
    if len({row.execution_generation for row in receipts}) > 1:
        return job, project, details, "historical_receipt_unverified"
    for receipt in receipts:
        generation = receipt.execution_generation
        if (receipt.slot not in SLOTS or not 0 < generation <= job.execution_generation
                or (job.extraction_generation is not None and generation != job.extraction_generation)):
            return job, project, details, "historical_receipt_unverified"
        claim = ExecutionClaim(job.id, project.id, reservation.id, reservation.user_id, "extraction", generation)
        try:
            verify_receipt(session, claim, project, receipt.slot, "source_recovery")
        except ExecutionRejected:
            return job, project, details, "historical_receipt_unverified"
        details["receipts"].append((receipt.slot, receipt.snapshot_id, generation, receipt.source_fingerprint))
    return job, project, details, None


def _execution_evidence(session, reservation, owner_id, *, protect_publication=True, uncertain_operation=None):
    job = session.get(IngestionJob, reservation.job_id, populate_existing=True) if reservation.job_id else None
    project = session.get(Project, reservation.project_id, populate_existing=True)
    if (reservation.user_id != owner_id or job is None or project is None
            or (job.project_id, project.owner_user_id) != (project.id, owner_id)):
        return job, project, {}, "historical_identity_unverified"
    linked = session.scalars(select(AnalysisReservation.id).where(
        AnalysisReservation.job_id == job.id, AnalysisReservation.project_id == project.id,
        AnalysisReservation.user_id == owner_id,
    ).limit(2)).all()
    if linked != [reservation.id]:
        return job, project, {}, "historical_identity_unverified"
    return _closed_evidence(session, reservation, job, project, protect_publication=protect_publication,
                            uncertain_operation=uncertain_operation)


def _matching_historical_source(row, project, owner_id, key, settings):
    details = row.provider_details or {}
    operation = {"extraction_metadata": "metadata", "extraction": "native_transcript"}.get(row.kind)
    if (project is None or row.slot not in SLOTS or operation is None or row.attempt < 1
            or details.get("operation") != operation or details.get("admission_policy") != "bounded-account-independent-1.0.0"
            or not row.operation_key):
        return False
    platform = getattr(project, f"{row.slot}_platform")
    try:
        canonical = input_url(getattr(project, f"{row.slot}_url"), platform, settings)
    except (ExtractionSafetyError, ValueError):
        return False
    return details.get("platform") == platform and source_key(owner_id, canonical) == key


def _uncertain_evidence(session, row, reservation, owner, key, settings):
    job, project, execution, reason = _execution_evidence(session, reservation, owner, uncertain_operation=row.id)
    details = row.provider_details or {}
    generation = details.get("execution_generation")
    admitted = operation_event(session, row, "extraction_admitted")
    started = operation_event(session, row, "extraction_started")
    if (reason is not None or row.state != "needs_reconciliation" or details.get("provider") != "supadata"
            or details.get("cost_status") != "unknown_outcome_reserved" or details.get("response_status") is not None
            or type(generation) is not int or not 0 < generation <= job.execution_generation
            or not admitted or not started or operation_event(session, row, OUTCOME_EVENT) is not None
            or not _matching_historical_source(row, project, owner, key, settings)):
        return {}, reason or "uncertain_operation_unverified"
    return {
        "execution": execution, "admission_event_id": admitted.id, "dispatch_event_id": started.id,
        "operation_fingerprint": hash_payload([row.operation_key, str(row.ceiling_usd), row.reserved_quantity, details]),
    }, None


def _history(session, owner_id, key, settings, *, reservation_id=None, uncertain_operation=None):
    from app.services.legacy_reconciliation import recorded_closure

    # Admission, dispatch, settlement and operator apply serialize on the owner entitlement.
    # Preview is read-only, and apply recomputes this snapshot under that lock.
    query = historical_source_query(owner_id, key, reservation_id=reservation_id, blocking_only=False)
    rows = session.execute(query.order_by(ProviderOperation.id).limit(MAX_OPERATIONS + 1)
                           .execution_options(populate_existing=True)).all()
    evidence, executions, legacy_closures = [], {}, {}
    has_blockers = False
    for row, reservation in rows[:MAX_OPERATIONS]:
        blocking = row.state != "safe_failure" and reservation.state != "completed"
        reason = None
        review = {"id": row.id, "reservation_id": reservation.id, "kind": row.kind, "slot": row.slot,
                  "attempt": row.attempt, "state": row.state, "blocking": blocking}
        if row.user_id != owner_id or (row.user_id, row.project_id) != (reservation.user_id, reservation.project_id):
            reason = "historical_identity_unverified"
        elif _has_conflict(session, row):
            reason = "historical_provider_evidence_unresolved"
        elif row.id == uncertain_operation:
            facts, reason = _uncertain_evidence(session, row, reservation, owner_id, key, settings)
            review.update(facts)
        elif row.state in UNRESOLVED_STATES:
            reason = "historical_provider_evidence_unresolved"
        elif row.state == "safe_failure" and not _verified_no_send(session, row):
            reason = "historical_no_send_unverified"
        elif blocking:
            if reservation.id not in legacy_closures:
                job = (session.get(IngestionJob, reservation.job_id, populate_existing=True)
                       if reservation.job_id else None)
                project, closure = None, None
                if job is not None and job.execution_generation == 0:
                    project = session.get(Project, reservation.project_id, populate_existing=True)
                    if project is not None:
                        closure = recorded_closure(session, reservation, job, project)
                legacy_closures[reservation.id] = project, closure
            project, closure = legacy_closures[reservation.id]
            if closure is not None:
                if not _matching_historical_source(row, project, owner_id, key, settings):
                    reason = "historical_source_identity_unverified"
                else:
                    review.update(blocking=False, legacy_closure={
                        "audit_id": closure.id, "evidence_fingerprint": closure.details["evidence_fingerprint"],
                    })
            else:
                if reservation.id not in executions:
                    executions[reservation.id] = _execution_evidence(
                        session, reservation, owner_id, uncertain_operation=uncertain_operation,
                    )
                job, project, execution, reason = executions[reservation.id]
                review.update(execution=execution, outcome=_provider_state(session, row, job, reservation))
                if reason is None and not _matching_historical_source(row, project, owner_id, key, settings):
                    reason = "historical_source_identity_unverified"
                if reason is None and review["outcome"]["certainty"] not in {"confirmed_ended", "externally_verified_closed"}:
                    reason = "historical_provider_end_unverified"
        has_blockers |= review["blocking"]
        evidence.append(dict(review, reason=reason))
    reason = ("too_much_historical_evidence" if len(rows) > MAX_OPERATIONS else
              next((item["reason"] for item in evidence if item["reason"]), None))
    if uncertain_operation is not None and not any(item["id"] == uncertain_operation for item in evidence):
        reason = reason or "uncertain_operation_unverified"
    return {"owner_id": owner_id, "source_key": key, "operations": evidence,
            "reason": reason or ("eligible" if has_blockers else "no_blocking_history")}


def _read_event(session, owner_id, kind, reference):
    return session.scalar(select(UsageEvent).where(
        UsageEvent.event_key == f"{kind}:{reference}", UsageEvent.user_id == owner_id,
        UsageEvent.kind == kind, UsageEvent.reference_id == reference,
    ))


def _record_event(session, owner_id, kind, reference, details):
    event(session, owner_id, kind, reference, details)
    stored = _read_event(session, owner_id, kind, reference)
    if stored is None or hash_payload(stored.details) != hash_payload(details):
        raise OperatorDenied("SOURCE_RECOVERY_AUDIT_CONFLICT")
    return stored


def _grant_reference(history):
    return hash_payload(history)


def _uncertain_reference(operation_id):
    return f"uncertain:{operation_id}"


def _headroom_reason(session, owner, settings):
    count = session.scalar(select(func.count()).select_from(ProviderOperation).where(
        ProviderOperation.kind.in_(EXTRACTION_KINDS), ProviderOperation.state.in_(UNRESOLVED_STATES),
    ))
    if count >= settings.extraction_max_concurrent_operations:
        return "extraction_capacity_unavailable"
    ceiling = Decimal(settings.provider_operation_ceiling_usd)
    for identity, limit in (("global", settings.global_budget_usd), (owner, settings.user_budget_usd)):
        ledger = session.get(BudgetAccount, identity, populate_existing=True)
        if ledger is None or ceiling <= 0 or ledger.reserved_usd + ceiling > Decimal(limit):
            return "extraction_budget_unavailable"
    return None


def _target(owner_id, project_id, slot):
    if slot not in SLOTS:
        raise OperatorDenied("INVALID_SOURCE_SLOT")
    return {"owner_id": canonical_id(owner_id), "project_id": canonical_id(project_id), "slot": slot}


def _target_history(session, target, settings):
    project = session.get(Project, target["project_id"], populate_existing=True)
    if project is None or project.owner_user_id != target["owner_id"]:
        raise OperatorDenied("SOURCE_OWNER_UNVERIFIED")
    slot = target["slot"]
    platform = getattr(project, f"{slot}_platform")
    try:
        canonical = input_url(getattr(project, f"{slot}_url"), platform, settings)
    except (ExtractionSafetyError, ValueError):
        raise OperatorDenied("SOURCE_IDENTITY_UNVERIFIED") from None
    operation_id = target.get("uncertain_operation")
    if operation_id is not None:
        operation = session.get(ProviderOperation, operation_id, populate_existing=True)
        if (operation is None or (operation.user_id, operation.project_id, operation.slot)
                != (target["owner_id"], project.id, slot)):
            raise OperatorDenied("SOURCE_OPERATION_SCOPE_UNVERIFIED")
    return _history(session, target["owner_id"], source_key(project.owner_user_id, canonical), settings,
                    uncertain_operation=operation_id)


def preview_source(operator, owner_id, project_id, slot, settings, *, uncertain_operation=None):
    target = _target(owner_id, project_id, slot)
    action = ACTION
    if uncertain_operation is not None:
        target["uncertain_operation"] = canonical_id(uncertain_operation)
        action = UNCERTAIN_ACTION
    with database_session() as session:
        operator.authorize(session)
        history = _target_history(session, target, settings)
        fingerprint = _grant_reference(history)
        reference = fingerprint if uncertain_operation is None else _uncertain_reference(uncertain_operation)
        prior = _read_event(session, owner_id, GRANTED, reference)
        reason = "already_authorized" if prior else history["reason"]
        if reason == "eligible" and uncertain_operation is not None:
            reason = _headroom_reason(session, owner_id, settings) or reason
        permitted = reason == "eligible"
        result = {"action": action, "target": target, "history": history, "permitted": permitted, "reason": reason,
                  "scope": {"max_analyses": 1, "operations": ["metadata", "native_transcript"],
                            "existing_pre_send_limits_apply": True}}
        if permitted:
            result.update(operator.issue(action, target, fingerprint, database_now(session)))
    diagnostic("SOURCE_RECOVERY_PREVIEW_GENERATED", operator_id=operator.principal.user_id, project_id=project_id)
    return result


def apply_source(operator, owner_id, project_id, slot, token, *, confirmation, settings, uncertain_operation=None):
    target = _target(owner_id, project_id, slot)
    action = ACTION
    if uncertain_operation is not None:
        target["uncertain_operation"] = canonical_id(uncertain_operation)
        action = UNCERTAIN_ACTION
    if confirmation != action:
        raise OperatorDenied("SOURCE_RECOVERY_CONFIRMATION_REQUIRED")
    ticket = operator.ticket(token, action, target)
    reference = ticket["fingerprint"] if uncertain_operation is None else _uncertain_reference(uncertain_operation)
    with database_session() as session:
        operator.authorize(session)
        if lock_entitlement(session, owner_id) is None:
            raise OperatorDenied("SOURCE_OWNER_UNVERIFIED")
        operator.authorize(session)
        require_fresh(session, ticket)
        prior = _read_event(session, owner_id, GRANTED, reference)
        if prior is not None:
            if (prior.details.get("request_id"), prior.details.get("operator_id")) != (
                ticket["id"], operator.principal.user_id,
            ):
                raise OperatorDenied("SOURCE_RECOVERY_ALREADY_AUTHORIZED")
            return {"authorization_id": prior.id, "source_key": prior.details["source_key"], "replayed": True}
        history = _target_history(session, target, settings)
        if _grant_reference(history) != ticket["fingerprint"]:
            raise OperatorDenied("STALE_PREVIEW")
        if history["reason"] != "eligible":
            raise OperatorDenied("SOURCE_RECOVERY_DENIED")
        if uncertain_operation is not None and _headroom_reason(session, owner_id, settings):
            raise OperatorDenied("SOURCE_RECOVERY_HEADROOM_UNAVAILABLE")
        operator.authorize(session)
        require_fresh(session, ticket)
        facts = {
            "request_id": ticket["id"], "operator_id": operator.principal.user_id, "target": target,
            "source_key": history["source_key"], "history": history,
        }
        if uncertain_operation is not None:
            facts.update(uncertain_operation=uncertain_operation, risk_acceptance=UNCERTAIN_ACTION,
                         expires_at=int((database_now(session) + UNCERTAIN_GRANT_LIFETIME).timestamp()))
        grant = _record_event(session, owner_id, GRANTED, reference, facts)
        result = {"authorization_id": grant.id, "source_key": history["source_key"], "replayed": False}
    diagnostic("SOURCE_RECOVERY_AUTHORIZED", operator_id=operator.principal.user_id, project_id=project_id,
               operator_audit_id=result["authorization_id"])
    return result


def _owner_events(owner_id, kind):
    return select(UsageEvent).where(UsageEvent.user_id == owner_id, UsageEvent.kind == kind)


def _valid_uncertain_grant(session, grant, owner_id, key, settings, *, reservation_id=None):
    facts = grant.details
    operation = facts.get("uncertain_operation")
    expiry = facts.get("expires_at")
    if (not isinstance(operation, str) or grant.event_key != f"{GRANTED}:{_uncertain_reference(operation)}"
            or facts.get("risk_acceptance") != UNCERTAIN_ACTION or type(expiry) is not int
            or database_now(session).timestamp() >= expiry):
        return False
    current = _history(session, owner_id, key, settings, reservation_id=reservation_id, uncertain_operation=operation)
    return current["reason"] == "eligible" and _grant_reference(current) == _grant_reference(facts.get("history"))


def available_grant(session, owner_id, key, settings):
    grants = _owner_events(owner_id, GRANTED).where(UsageEvent.details["source_key"].as_string() == key)
    if session.scalar(grants.with_only_columns(UsageEvent.id).limit(1)) is None:
        return None
    history = _history(session, owner_id, key, settings)
    grant = _read_event(session, owner_id, GRANTED, _grant_reference(history)) if history["reason"] == "eligible" else None
    if grant is None:
        # Select the exact unresolved operation for this source. Historical grants
        # remain auditable and cannot compete with a current authorization.
        unresolved = [row["id"] for row in history["operations"] if row["state"] in UNRESOLVED_STATES]
        if len(unresolved) != 1:
            return None
        grant = _read_event(session, owner_id, GRANTED, _uncertain_reference(unresolved[0]))
        if (grant is None or grant.details.get("source_key") != key
                or not _valid_uncertain_grant(session, grant, owner_id, key, settings)):
            return None
    if grant is None or _read_event(session, owner_id, BOUND, grant.id) is not None:
        return None
    return grant


def bind_grant(session, reservation, slot, grant):
    if grant.user_id != reservation.user_id or _read_event(session, reservation.user_id, BOUND, grant.id) is not None:
        raise historical_source_denial()
    _record_event(session, reservation.user_id, BOUND, grant.id, {
        "source_key": grant.details["source_key"], "slot": slot, "reservation_id": reservation.id,
        "project_id": reservation.project_id, "job_id": reservation.job_id,
    })


def _bindings(owner_id, reservation_id):
    return _owner_events(owner_id, BOUND).where(UsageEvent.details["reservation_id"].as_string() == reservation_id)


def uses_recovery(session, owner_id, reservation_id, key):
    query = _bindings(owner_id, reservation_id).where(UsageEvent.details["source_key"].as_string() == key)
    return session.scalar(query.with_only_columns(UsageEvent.id).limit(1)) is not None


def authorize_operation(session, execution, slot, key, settings):
    owner, reservation_id = execution.user_id, execution.reservation_id
    rows = session.scalars(_bindings(owner, reservation_id).where(
        UsageEvent.details["slot"].as_string() == slot,
    ).limit(2)).all()
    if not rows:
        if historical_source_blocked(session, owner, key, reservation_id=reservation_id):
            raise historical_source_denial()
        return None
    bound = rows[0]
    if len(rows) != 1 or (bound.event_key, bound.details.get("source_key"), bound.details.get("project_id"),
                          bound.details.get("job_id")) != (f"{BOUND}:{bound.reference_id}", key, execution.project_id,
                                                         execution.job_id):
        raise historical_source_denial()
    grant_record = session.get(UsageEvent, bound.reference_id)
    if (grant_record is None or grant_record.user_id != owner or grant_record.kind != GRANTED
            or grant_record.details.get("source_key") != key):
        raise historical_source_denial()
    if "uncertain_operation" in grant_record.details:
        if not _valid_uncertain_grant(session, grant_record, owner, key, settings, reservation_id=reservation_id):
            raise historical_source_denial()
        return grant_record.id
    if not source_blocked(session, owner, key, reservation_id=reservation_id):
        # Keep the original binding and dispatch history for already authorized reservations.
        return bound.reference_id
    history = _history(session, owner, key, settings, reservation_id=reservation_id)
    grant = _read_event(session, owner, GRANTED, _grant_reference(history))
    if history["reason"] != "eligible" or grant is None or grant.id != bound.reference_id:
        raise historical_source_denial()
    return grant.id


def record_first_dispatch(session, recovery_id, operation, *, cached_preflight=False):
    prior = _read_event(session, operation.user_id, DISPATCHED, recovery_id)
    scope = {"reservation_id": operation.reservation_id, "slot": operation.slot}
    if prior is not None:
        if any(prior.details.get(field) != value for field, value in scope.items()):
            raise historical_source_denial()
        return
    if operation.kind != "extraction_metadata" and not (operation.kind == "extraction" and cached_preflight):
        raise historical_source_denial()
    _record_event(session, operation.user_id, DISPATCHED, recovery_id, dict(scope, operation_id=operation.id))

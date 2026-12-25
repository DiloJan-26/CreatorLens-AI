"""Owned provider attempts and conservative USD reservations; history is preserved."""
from app.core.config import setting_value
from dataclasses import replace
from datetime import datetime, UTC
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4
from sqlalchemy import select, func
from app.core.failures import OperationalHTTPError
from app.core.logging import bind_diagnostics
from app.core.access import owned_project, require_principal
from app.core.config import get_settings
from app.core.request_limits import enforce_rate
from app.db.session import database_session
from app.db.models.account import AnalysisReservation, BudgetAccount, ProviderOperation, UsageEvent
from app.services.account_usage import event
from app.services.execution_authority import (
    STAGES, _utc, check_live_deadline, current_execution, database_now, fence,
    lock_execution_job, matching_outbox, reject, require_execution, validate_locked_execution,
)
from app.services.provider_settlement import (
    EXTRACTION_KINDS, OPEN_FOR_REVIEW, ProviderDecision, financial_review_required, lock_provider_operation,
    record_confirmed_outcome, report,
)
from app.extraction.policy import configuration, input_url, source_key, SLOTS, POLICY_VERSION, SUPPORTED_PLATFORMS, ExtractionSafetyError



def extraction_denial(status, message, code):
    return OperationalHTTPError(status, message, code=code, subsystem="extraction",
                                stage="provider_admission", dispatch="not_sent",
                                response_received=False)


def historical_source_query(user_id, key, *, reservation_id=None, blocking_only=True):
    query = select(ProviderOperation, AnalysisReservation).join(
        AnalysisReservation, AnalysisReservation.id == ProviderOperation.reservation_id,
    ).where(
        ProviderOperation.user_id == user_id,
        ProviderOperation.provider_details["source_key"].as_string() == key,
    )
    if reservation_id is not None:
        query = query.where(ProviderOperation.reservation_id != reservation_id)
    if blocking_only:
        query = query.where(ProviderOperation.state != "safe_failure", AnalysisReservation.state != "completed")
    return query


def historical_source_blocked(session, user_id, key, *, reservation_id=None):
    from app.services.source_recovery import source_blocked
    return source_blocked(session, user_id, key, reservation_id=reservation_id)


def historical_source_denial():
    return extraction_denial(
        409, "Previous extraction of this source requires reconciliation; project recreation cannot reset it.",
        "HISTORICAL_EXTRACTION_REVIEW",
    )


def admit(session, principal, project_id, slot, url, platform, operation, *, settings=None, rate=True):
    if platform not in SUPPORTED_PLATFORMS:
        raise extraction_denial(403, "Unsupported extraction platform.", "UNSUPPORTED_OPERATION")
    settings = settings or get_settings()
    configuration(settings)
    if slot not in SLOTS or operation not in {"metadata", "native_transcript"}:
        raise extraction_denial(403, "Unsupported bounded extraction operation.", "UNSUPPORTED_OPERATION")
    normalized = input_url(url, platform, settings)
    if rate:
        enforce_rate(settings, principal.user_id, "paid")
    project = owned_project(session, project_id, principal)
    expected = getattr(project, slot + "_url")
    if input_url(expected, getattr(project, slot + "_platform"), settings) != normalized:
        raise extraction_denial(409, "Extraction source does not match the admitted content slot.", "EXTRACTION_SOURCE_MISMATCH")
    budgets = [session.scalar(select(BudgetAccount).where(BudgetAccount.id == key).with_for_update()) for key in ("global", principal.user_id)]
    execution = require_execution("provider_admission", "extraction")
    if (execution.project_id, execution.user_id) != (project_id, principal.user_id):
        reject("EXECUTION_OWNERSHIP_MISMATCH", "provider_admission", execution)
    job, reservation = fence(session, execution, "provider_admission")
    kind = "extraction_metadata" if operation == "metadata" else "extraction"
    previous = session.scalars(select(ProviderOperation).where(ProviderOperation.reservation_id == reservation.id, ProviderOperation.kind == kind, ProviderOperation.slot == slot).order_by(ProviderOperation.attempt)).all()
    maximum = setting_value(settings,'extraction_metadata_attempts_per_slot') if operation == "metadata" else setting_value(settings,'extraction_transcript_attempts_per_slot')
    if len(previous) >= maximum or previous and previous[-1].state != "safe_failure":
        raise extraction_denial(409, "Slot attempt bound reached or prior outcome is not safely retryable.", "EXTRACTION_ATTEMPT_LIMIT")
    snapshot_id = None
    if operation == "native_transcript":
        preflight = session.scalar(select(ProviderOperation).where(ProviderOperation.reservation_id == reservation.id, ProviderOperation.kind == "extraction_metadata", ProviderOperation.slot == slot, ProviderOperation.state == "completed"))
        if preflight is None:
            from app.db.repositories.storage_repository import metadata_preflight_snapshot
            snapshot_id = metadata_preflight_snapshot(session, execution, slot, normalized, platform, settings)
            if snapshot_id is None:
                raise extraction_denial(409, "Verified metadata duration required before transcription.", "METADATA_PREFLIGHT_REQUIRED")
        else:
            if (preflight.provider_details or {}).get("source_key") != source_key(principal.user_id, normalized):
                raise extraction_denial(409, "Verified metadata duration required before transcription.", "METADATA_PREFLIGHT_REQUIRED")
            from app.extraction.policy import checked_duration
            checked_duration((preflight.provider_details or {}).get("verified_duration_seconds"), settings)
    in_flight = session.scalar(select(func.count()).select_from(ProviderOperation).where(ProviderOperation.kind.in_(["extraction", "extraction_metadata"]), ProviderOperation.state.in_(["admitted", "running", "needs_reconciliation"])))
    if in_flight >= settings.extraction_max_concurrent_operations:
        raise extraction_denial(409, "Approved extraction concurrency bound reached.", "EXTRACTION_CONCURRENCY_LIMIT")
    key = source_key(principal.user_id, normalized)
    from app.services.source_recovery import authorize_operation
    recovery_id = authorize_operation(session, execution, slot, key, settings)
    # Provider account allowance is enforced by Supadata. Keep durable attempts
    # and conservative USD reservations; do not invent a prepaid credit balance.
    from app.extraction.policy import observed_price
    price = observed_price(settings, operation)
    ceiling = Decimal(settings.provider_operation_ceiling_usd)
    if price and Decimal(price["allocated_unit_usd"]) > ceiling:
        raise extraction_denial(403, "Known extraction price exceeds the configured operation ceiling.", "EXTRACTION_PRICE_CEILING")
    if any(b is None for b in budgets) or budgets[0].reserved_usd + ceiling > Decimal(settings.global_budget_usd) or budgets[1].reserved_usd + ceiling > Decimal(settings.user_budget_usd):
        raise extraction_denial(403, "Estimated USD spending allowance exhausted.", "EXTRACTION_BUDGET_EXHAUSTED")
    check_live_deadline(session, job, execution, "provider_admission")
    for budget in budgets:
        budget.reserved_usd += ceiling
    attempt = len(previous) + 1
    operation_key = sha256(f"{reservation.id}:{slot}:{kind}:{attempt}:{key}".encode()).hexdigest()
    details = dict(price or {}, provider="supadata", operation=operation,
                   policy_version=POLICY_VERSION, admission_policy="bounded-account-independent-1.0.0",
                   source_key=key, platform=platform, quantity_unit="request",
                   estimated_cost_usd=price["allocated_unit_usd"] if price else None,
                   actual_billed_cost_usd=None, reported_usage=None, estimated_quantity=1,
                   cost_status="bounded_prepaid_estimate" if price else "pricing_unavailable",
                   settlement="reserved", provider_request_id=None, execution_generation=execution.generation)
    if recovery_id is not None:
        details["source_recovery_authorization_id"] = recovery_id
    if snapshot_id is not None:
        details["metadata_preflight_snapshot_id"] = snapshot_id
    row = ProviderOperation(id=str(uuid4()), reservation_id=reservation.id, project_id=project_id,
                            user_id=principal.user_id, kind=kind, slot=slot, attempt=attempt,
                            state="admitted", ceiling_usd=ceiling, operation_key=operation_key,
                            billing_pool=None, reserved_quantity=1, provider_details=details)
    session.add(row)
    session.flush()
    event(session, principal.user_id, "extraction_admitted", row.id, {"provider": "supadata", "operation": operation, "slot": slot, "attempt": attempt, "reserved_usd": str(ceiling), "recorded_requests": 1})
    return row.id


def claim(session, operation_id, principal):
    execution = require_execution("provider_dispatch", "extraction")
    if execution.user_id != principal.user_id:
        raise ExtractionSafetyError("Provider operation is not owned by this worker.")
    job = lock_execution_job(session, execution, "provider_dispatch")
    reservation = validate_locked_execution(session, execution, job, "provider_dispatch")
    row = session.scalar(select(ProviderOperation).where(
        ProviderOperation.id == operation_id,
        ProviderOperation.reservation_id == execution.reservation_id,
        ProviderOperation.project_id == execution.project_id,
        ProviderOperation.user_id == execution.user_id,
    ).with_for_update().execution_options(populate_existing=True))
    if (not row or row.state != "admitted"
            or (row.provider_details or {}).get("execution_generation") != execution.generation):
        raise ExtractionSafetyError("Provider work is revoked, duplicate or requires reconciliation.")
    from app.services.source_recovery import authorize_operation, record_first_dispatch
    details = row.provider_details
    settings = get_settings()
    recovery_id = authorize_operation(session, execution, row.slot, details.get("source_key"), settings)
    if recovery_id != details.get("source_recovery_authorization_id") or (
        recovery_id is not None and row.kind not in EXTRACTION_KINDS
    ):
        raise historical_source_denial()
    cached_preflight = details.get("metadata_preflight_snapshot_id")
    if cached_preflight is not None:
        from app.db.repositories.storage_repository import metadata_preflight_snapshot
        from app.services.execution_authority import lock_execution_project
        project = lock_execution_project(session, execution, "provider_dispatch")
        platform = getattr(project, f"{row.slot}_platform")
        canonical = input_url(getattr(project, f"{row.slot}_url"), platform, settings)
        if (source_key(principal.user_id, canonical) != details.get("source_key")
                or metadata_preflight_snapshot(session, execution, row.slot, canonical, platform, settings) != cached_preflight):
            raise extraction_denial(409, "Verified metadata changed before transcription.", "METADATA_PREFLIGHT_REQUIRED")
    if recovery_id is not None:
        record_first_dispatch(session, recovery_id, row, cached_preflight=cached_preflight is not None)
    check_live_deadline(session, job, execution, "provider_dispatch")
    row.state = "running"
    event(session, row.user_id, "extraction_started", row.id)
    bind_diagnostics(job_id=reservation.job_id, reservation_id=row.reservation_id)
    return dict(row.provider_details)


def settle_outcome(session, operation_id, state, *, response_status=None, request_id=None,
                   verified_duration=None, latency_ms=None, require_live_result=False):
    """Stage authenticated adapter evidence in the caller's transaction."""
    if state not in {"completed", "unavailable", "safe_failure", "needs_reconciliation"}:
        raise ValueError("Invalid provider settlement.")
    row, job, reservation = lock_provider_operation(session, operation_id)
    if row is None or row.kind not in EXTRACTION_KINDS:
        report("SETTLEMENT_IDENTITY_UNVERIFIED", None, operation_id=operation_id)
        return ProviderDecision(operation_id, "identity_unverified", review_required=True)
    previous = row.state
    from app.services.provider_settlement import (
        EXTERNAL_CLOSED, EXTERNAL_EVENT, operation_event, reconcile_late_external_outcome,
    )
    if previous == EXTERNAL_CLOSED or (previous == "needs_reconciliation"
                                       and operation_event(session, row, EXTERNAL_EVENT) is not None):
        if state == "needs_reconciliation":
            return ProviderDecision(operation_id, "unchanged", review_required=True)
        return reconcile_late_external_outcome(session, row, job, state,
                                               response_status=response_status, request_id=request_id)
    details = dict(row.provider_details or {})
    review_required = financial_review_required(job, reservation)
    if state == "needs_reconciliation":
        if previous not in {"admitted", "running"}:
            return ProviderDecision(operation_id, "unchanged", review_required=previous == state or review_required)
    else:
        # An admitted Supadata operation has no durable dispatch transition.
        if previous == "admitted":
            return ProviderDecision(operation_id, "dispatch_unverified", review_required=True)
        if previous == "needs_reconciliation" and (
            not dispatch_recorded(session, row)
            or (state != "safe_failure" and type(response_status) is not int)
        ):
            return ProviderDecision(operation_id, "dispatch_unverified", review_required=True)
        decision = record_confirmed_outcome(
            session, row, job, state, provenance="supadata_adapter",
            response_status=response_status, verified_duration=verified_duration,
        )
        decision = replace(decision, review_required=decision.review_required or review_required)
        if decision.decision != "recorded" or previous not in {"running", "needs_reconciliation"}:
            return decision
    row.state = state
    details.update(settlement=state, response_status=response_status,
                   finished_at=datetime.now(UTC).isoformat(), provider_request_id=request_id, latency_ms=latency_ms)
    if verified_duration is not None and details.get("operation") == "metadata":
        details["verified_duration_seconds"] = verified_duration
    if state == "safe_failure":
        details.update(cost_status="known_no_request_sent",estimated_cost_usd="0",estimated_quantity=0,known_billable_quantity=0)
    if state == "needs_reconciliation":
        details.update(cost_status="unknown_outcome_reserved", estimated_cost_usd=None)
        if reservation.state in OPEN_FOR_REVIEW:
            reservation.state = "needs_reconciliation"
    elif previous == "needs_reconciliation" and state != "safe_failure":
        details["cost_status"] = "ended_cost_unconfirmed"
    row.provider_details = details
    # Full credit and USD reservations remain counted even after known failures.
    event(session, row.user_id, "extraction_" + state, row.id,
          {"provider": "supadata", "operation": details.get("operation"), "response_status": response_status})
    if state == "needs_reconciliation":
        return ProviderDecision(operation_id, "uncertain", True, review_required=True, response_accepted=True)
    accepted = previous == "running" and (
        not require_live_result or state == "safe_failure" or _response_can_be_used(session, row, job, reservation)
    )
    if not accepted:
        report("LATE_PROVIDER_OUTCOME_RECORDED", reservation.id, job_id=job.id if job else None,
               operation_id=row.id)
    return replace(decision, capacity_released=True, response_accepted=accepted)


def _response_can_be_used(session, row, job, reservation):
    claim = current_execution.get()
    if (claim is None or job is None or claim.phase != "extraction"
            or (claim.job_id, claim.reservation_id, claim.project_id, claim.user_id) !=
            (job.id, reservation.id, reservation.project_id, reservation.user_id)
            or claim.generation != job.execution_generation
            or claim.generation != (row.provider_details or {}).get("execution_generation")
            or job.status not in STAGES["extraction"] or reservation.state != "processing"
            or job.lease_expires_at is None or job.execution_deadline_at is None):
        return False
    outbox = matching_outbox(session, claim)
    return bool(outbox and outbox.state == "claimed"
                and database_now(session) < min(_utc(job.lease_expires_at), _utc(job.execution_deadline_at)))


def dispatch_recorded(session, row):
    return has_operation_event(session, row, "extraction_started")


def has_operation_event(session, row, kind):
    return session.scalar(select(UsageEvent.id).where(
        UsageEvent.event_key == f"{kind}:{row.id}", UsageEvent.user_id == row.user_id,
    )) is not None


def finish(session, operation_id, state, **kwargs):
    return settle_outcome(session, operation_id, state, **kwargs).response_accepted


def begin_current(project_id, slot, url, platform, operation):
    principal = require_principal()
    with database_session() as session:
        identifier = admit(session, principal, project_id, slot, url, platform, operation)
    with database_session() as session:
        claim(session, identifier, principal)
    return identifier


def settle_current_outcome(identifier, state, **kwargs):
    """Return the adapter decision only after the settlement transaction commits."""
    with database_session() as session:
        return settle_outcome(session, identifier, state, require_live_result=True, **kwargs)


def finish_current(identifier, state, **kwargs):
    return settle_current_outcome(identifier, state, **kwargs).response_accepted


def public_operation(row):
    details = row.provider_details or {}
    # Explicit allowlist: never return URLs, raw requests, headers or provider bodies.
    return {"id": row.id, "reservation_id": row.reservation_id, "slot": row.slot,
            "attempt": row.attempt, "state": row.state, "reserved_usd": str(row.ceiling_usd),
            "reserved_credits": row.reserved_quantity if row.billing_pool else None,
            "recorded_requests": row.reserved_quantity if not row.billing_pool else None,
            **{key: details.get(key) for key in ("provider", "operation", "tier", "pricing_policy", "policy_version", "billing_unit", "reported_usage", "estimated_quantity", "known_billable_quantity", "estimated_cost_usd", "actual_billed_cost_usd", "estimate_basis", "cost_status", "settlement", "latency_ms")}}

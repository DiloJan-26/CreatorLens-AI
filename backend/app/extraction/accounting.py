"""Owned provider attempts and conservative USD reservations; history is preserved."""
from app.core.config import setting_value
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
from app.db.models.account import AppUser, UserEntitlement, BudgetAccount, ProviderOperation, AnalysisReservation, DispatchOutbox
from app.services.account_usage import latest_reservation, event
from app.extraction.policy import configuration, input_url, source_key, SLOTS, POLICY_VERSION, SUPPORTED_PLATFORMS, ExtractionSafetyError



def extraction_denial(status, message, code):
    return OperationalHTTPError(status, message, code=code, subsystem="extraction",
                                stage="provider_admission", dispatch="not_sent",
                                response_received=False)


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
    entitlement = session.scalar(select(UserEntitlement).where(UserEntitlement.user_id == principal.user_id).with_for_update())
    user = session.get(AppUser, principal.user_id, populate_existing=True)
    reservation = latest_reservation(session, project_id)
    if not user or user.status != "active" or not entitlement or not reservation or reservation.user_id != principal.user_id or reservation.state not in {"reserved", "processing"}:
        raise extraction_denial(409, "Active owned analysis admission required.", "INVALID_RESERVATION")
    # A task must have claimed this exact durable outbox; an API call cannot borrow its reservation.
    outbox = session.get(DispatchOutbox, reservation.job_id) if reservation.job_id else None
    if not outbox or outbox.state != "claimed" or outbox.reservation_id != reservation.id:
        raise extraction_denial(409, "Only authoritative claimed ingestion work can invoke extraction.", "INVALID_WORKER_CLAIM")
    kind = "extraction_metadata" if operation == "metadata" else "extraction"
    previous = session.scalars(select(ProviderOperation).where(ProviderOperation.reservation_id == reservation.id, ProviderOperation.kind == kind, ProviderOperation.slot == slot).order_by(ProviderOperation.attempt)).all()
    maximum = setting_value(settings,'extraction_metadata_attempts_per_slot') if operation == "metadata" else setting_value(settings,'extraction_transcript_attempts_per_slot')
    if len(previous) >= maximum or previous and previous[-1].state != "safe_failure":
        raise extraction_denial(409, "Slot attempt bound reached or prior outcome is not safely retryable.", "EXTRACTION_ATTEMPT_LIMIT")
    if operation == "native_transcript":
        preflight = session.scalar(select(ProviderOperation).where(ProviderOperation.reservation_id == reservation.id, ProviderOperation.kind == "extraction_metadata", ProviderOperation.slot == slot, ProviderOperation.state == "completed"))
        if not preflight or (preflight.provider_details or {}).get("source_key") != source_key(principal.user_id, normalized):
            raise extraction_denial(409, "Completed metadata duration preflight required before transcription.", "METADATA_PREFLIGHT_REQUIRED")
        from app.extraction.policy import checked_duration
        checked_duration((preflight.provider_details or {}).get("verified_duration_seconds"), settings)
    in_flight = session.scalar(select(func.count()).select_from(ProviderOperation).where(ProviderOperation.kind.in_(["extraction", "extraction_metadata"]), ProviderOperation.state.in_(["admitted", "running", "needs_reconciliation"])))
    if in_flight >= settings.extraction_max_concurrent_operations:
        raise extraction_denial(409, "Approved extraction concurrency bound reached.", "EXTRACTION_CONCURRENCY_LIMIT")
    key = source_key(principal.user_id, normalized)
    # Recreating a project cannot erase unknown/failed billing or buy free retries.
    historical = session.scalars(select(ProviderOperation).where(ProviderOperation.user_id == principal.user_id, ProviderOperation.reservation_id != reservation.id, ProviderOperation.provider_details["source_key"].as_string() == key)).all()
    if any(op.state != "safe_failure" and session.get(AnalysisReservation, op.reservation_id).state != "completed" for op in historical):
        raise extraction_denial(409, "Previous extraction of this source requires reconciliation; project recreation cannot reset it.", "HISTORICAL_EXTRACTION_REVIEW")
    # Provider account allowance is enforced by Supadata. Keep durable attempts
    # and conservative USD reservations; do not invent a prepaid credit balance.
    from app.extraction.policy import observed_price
    price = observed_price(settings, operation)
    ceiling = Decimal(settings.provider_operation_ceiling_usd)
    if price and Decimal(price["allocated_unit_usd"]) > ceiling:
        raise extraction_denial(403, "Known extraction price exceeds the configured operation ceiling.", "EXTRACTION_PRICE_CEILING")
    if any(b is None for b in budgets) or budgets[0].reserved_usd + ceiling > Decimal(settings.global_budget_usd) or budgets[1].reserved_usd + ceiling > Decimal(settings.user_budget_usd):
        raise extraction_denial(403, "Estimated USD spending allowance exhausted.", "EXTRACTION_BUDGET_EXHAUSTED")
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
                   settlement="reserved", provider_request_id=None)
    row = ProviderOperation(id=str(uuid4()), reservation_id=reservation.id, project_id=project_id,
                            user_id=principal.user_id, kind=kind, slot=slot, attempt=attempt,
                            state="admitted", ceiling_usd=ceiling, operation_key=operation_key,
                            billing_pool=None, reserved_quantity=1, provider_details=details)
    session.add(row)
    session.flush()
    event(session, principal.user_id, "extraction_admitted", row.id, {"provider": "supadata", "operation": operation, "slot": slot, "attempt": attempt, "reserved_usd": str(ceiling), "recorded_requests": 1})
    return row.id


def claim(session, operation_id, principal):
    row = session.scalar(select(ProviderOperation).where(ProviderOperation.id == operation_id).with_for_update())
    if not row or row.user_id != principal.user_id:
        raise ExtractionSafetyError("Provider operation is not owned by this worker.")
    owned_project(session, row.project_id, principal)
    user = session.get(AppUser, row.user_id, populate_existing=True)
    reservation = session.get(AnalysisReservation, row.reservation_id, populate_existing=True)
    if not user or user.status != "active" or reservation.state not in {"reserved", "processing"} or row.state != "admitted":
        raise ExtractionSafetyError("Provider work is revoked, duplicate or requires reconciliation.")
    row.state = "running"
    event(session, row.user_id, "extraction_started", row.id)
    bind_diagnostics(job_id=reservation.job_id, reservation_id=row.reservation_id)
    return dict(row.provider_details)


def finish(session, operation_id, state, *, response_status=None, request_id=None, verified_duration=None, latency_ms=None):
    if state not in {"completed", "unavailable", "safe_failure", "needs_reconciliation"}:
        raise ValueError("Invalid provider settlement.")
    row = session.scalar(select(ProviderOperation).where(ProviderOperation.id == operation_id).with_for_update())
    # Late responses cannot revive uncertain work or double-settle a terminal operation.
    if not row or row.state not in {"admitted", "running"}:
        return False
    row.state = state
    details = dict(row.provider_details or {})
    details.update(settlement=state, response_status=response_status,
                   finished_at=datetime.now(UTC).isoformat(), provider_request_id=request_id, latency_ms=latency_ms)
    if verified_duration is not None and details.get("operation") == "metadata":
        details["verified_duration_seconds"] = verified_duration
    if state == "safe_failure":
        details.update(cost_status="known_no_request_sent",estimated_cost_usd="0",estimated_quantity=0,known_billable_quantity=0)
    if state == "needs_reconciliation":
        details.update(cost_status="unknown_outcome_reserved", estimated_cost_usd=None)
        reservation = session.get(AnalysisReservation, row.reservation_id)
        if reservation.state in {"reserved", "processing"}:
            reservation.state = "needs_reconciliation"
    row.provider_details = details
    # Full credit and USD reservations remain counted even after known failures.
    event(session, row.user_id, "extraction_" + state, row.id,
          {"provider": "supadata", "operation": details.get("operation"), "response_status": response_status})
    return True


def begin_current(project_id, slot, url, platform, operation):
    principal = require_principal()
    with database_session() as session:
        identifier = admit(session, principal, project_id, slot, url, platform, operation)
    with database_session() as session:
        claim(session, identifier, principal)
    return identifier


def finish_current(identifier, state, **kwargs):
    with database_session() as session:
        return finish(session, identifier, state, **kwargs)


def public_operation(row):
    details = row.provider_details or {}
    # Explicit allowlist: never return URLs, raw requests, headers or provider bodies.
    return {"id": row.id, "reservation_id": row.reservation_id, "slot": row.slot,
            "attempt": row.attempt, "state": row.state, "reserved_usd": str(row.ceiling_usd),
            "reserved_credits": row.reserved_quantity if row.billing_pool else None,
            "recorded_requests": row.reserved_quantity if not row.billing_pool else None,
            **{key: details.get(key) for key in ("provider", "operation", "tier", "pricing_policy", "policy_version", "billing_unit", "reported_usage", "estimated_quantity", "known_billable_quantity", "estimated_cost_usd", "actual_billed_cost_usd", "estimate_basis", "cost_status", "settlement", "latency_ms")}}

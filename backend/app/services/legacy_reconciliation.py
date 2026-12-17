"""Private closure of exact pre-fencing extraction records using their original ledger."""

from datetime import datetime
from hashlib import sha256

from sqlalchemy import select

from app.core.config import get_settings
from app.db.models.account import AnalysisReservation, DispatchOutbox, ProviderOperation, UsageEvent
from app.db.models.evidence_chunk import EvidenceChunk
from app.db.models.extraction_receipt import ExtractionReceipt
from app.db.models.project import Project
from app.db.session import database_session
from app.extraction.policy import ExtractionSafetyError, input_url, source_key
from app.services.account_usage import event
from app.services.execution_authority import _utc, database_now
from app.services.hash_service import hash_payload
from app.services.operator_access import OperatorDenied, canonical_id, diagnostic, require_fresh
from app.services.provider_settlement import lock_reservation_scope


ACTION = "resolve_legacy_extraction"
AUDIT = "legacy_extraction_closed"
MAX_OPERATIONS = 64


def _timestamp(value):
    try:
        return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except (ValueError, TypeError, AttributeError):
        return None


def snapshot(session, reservation, job, project):
    """Read-only evidence. Callers applying decisions already hold the owner/job locks."""
    from app.services.usage_reconciliation import _has_conflict

    reason = None
    outboxes = session.scalars(select(DispatchOutbox).where(
        DispatchOutbox.reservation_id == reservation.id,
    ).order_by(DispatchOutbox.id).limit(3).execution_options(populate_existing=True)).all()
    linked = session.scalars(select(AnalysisReservation.id).where(
        AnalysisReservation.job_id == reservation.job_id,
    ).limit(2)).all()
    reserved = session.scalar(select(UsageEvent).where(
        UsageEvent.event_key == f"analysis_reserved:{reservation.id}",
        UsageEvent.user_id == reservation.user_id, UsageEvent.reference_id == reservation.id,
        UsageEvent.kind == "analysis_reserved",
    ))
    if (job is None or project is None or linked != [reservation.id]
            or (job.project_id, project.owner_user_id) != (reservation.project_id, reservation.user_id)):
        reason = "legacy_identity_unverified"
    elif reserved is None:
        reason = "legacy_reservation_ledger_unverified"
    elif (job.status != "FAILED" or job.execution_generation != 0 or job.execution_deadline_at is not None
          or job.lease_expires_at is not None or job.extraction_generation is not None or job.completed_at is None
          or reservation.state not in {"needs_reconciliation", "failed"}):
        reason = "legacy_execution_not_retired"
    elif (job.index_publication_digest or reservation.completion_mode
          or session.scalar(select(ExtractionReceipt.job_id).where(ExtractionReceipt.job_id == job.id).limit(1))
          or session.scalar(select(EvidenceChunk.id).where(EvidenceChunk.project_id == project.id).limit(1))):
        reason = "legacy_publication_protected"
    elif (not any(row.id == job.id for row in outboxes) or any(
        (row.id, row.task_name) not in {(job.id, "creatorlens.ingest_project"),
                                      (f"index:{job.id}", "creatorlens.index_project")}
        or row.argument != job.id or row.state not in {"claimed", "closed", "exhausted"}
        for row in outboxes
    )):
        reason = "legacy_dispatch_not_retired"

    operations = session.scalars(select(ProviderOperation).where(
        ProviderOperation.reservation_id == reservation.id,
    ).order_by(ProviderOperation.id).limit(MAX_OPERATIONS + 1).execution_options(populate_existing=True)).all()
    if not operations or len(operations) > MAX_OPERATIONS:
        reason = reason or "legacy_operation_count_unverified"
    evidence = []
    for operation in operations[:MAX_OPERATIONS]:
        details = operation.provider_details or {}
        expected_operation = {"extraction_metadata": "metadata", "extraction": "native_transcript"}.get(operation.kind)
        identity_valid = False
        if project is not None and operation.slot in {"content_1", "content_2"}:
            try:
                platform = getattr(project, operation.slot + "_platform")
                url = input_url(getattr(project, operation.slot + "_url"), platform, get_settings())
                key = source_key(reservation.user_id, url)
                identity_valid = (
                    (operation.user_id, operation.project_id) == (reservation.user_id, reservation.project_id)
                    and details.get("source_key") == key and details.get("platform") == platform
                    and details.get("provider") == "supadata" and details.get("operation") == expected_operation
                    and details.get("admission_policy") == "bounded-account-independent-1.0.0"
                    and expected_operation is not None and operation.attempt > 0
                    and operation.operation_key == sha256(
                        f"{reservation.id}:{operation.slot}:{operation.kind}:{operation.attempt}:{key}".encode()
                    ).hexdigest()
                )
            except (ExtractionSafetyError, ValueError):
                pass
        events = session.scalars(select(UsageEvent).where(
            UsageEvent.reference_id == operation.id,
            UsageEvent.kind.like("extraction_%"),
        ).order_by(UsageEvent.created_at, UsageEvent.id)).all()
        ordered_kinds = ["extraction_admitted", "extraction_started", "extraction_completed"]
        events = sorted(events, key=lambda row: ordered_kinds.index(row.kind) if row.kind in ordered_kinds else 3)
        kinds = [row.kind for row in events]
        finished = _timestamp(details.get("finished_at"))
        event_valid = kinds == ordered_kinds and all(
            row.user_id == operation.user_id and row.event_key == f"{row.kind}:{operation.id}"
            for row in events
        )
        if event_valid:
            admitted, started, completed = events
            event_valid = (
                admitted.details.get("provider") == completed.details.get("provider") == "supadata"
                and admitted.details.get("operation") == completed.details.get("operation") == expected_operation
                and admitted.details.get("slot") == operation.slot
                and type(admitted.details.get("attempt")) is int and admitted.details["attempt"] == operation.attempt
                and type(completed.details.get("response_status")) is int and completed.details["response_status"] == 200
                and finished is not None and _utc(operation.created_at) <= _utc(admitted.created_at)
                <= _utc(started.created_at) <= finished <= _utc(completed.created_at)
                and job is not None and job.completed_at is not None
                and _utc(completed.created_at) <= _utc(job.completed_at)
                and reserved is not None and _utc(reserved.created_at) <= _utc(operation.created_at)
            )
        if (not identity_valid or not event_valid or operation.state != "completed"
                or type(details.get("response_status")) is not int or details["response_status"] != 200
                or details.get("settlement") != "completed" or details.get("execution_generation") is not None
                or _has_conflict(session, operation)
                or session.scalar(select(UsageEvent.id).where(
                    UsageEvent.event_key == f"provider_confirmed_outcome:{operation.id}",
                )) is not None):
            reason = reason or "legacy_provider_evidence_unverified"
        evidence.append({
            "operation_id": operation.id, "source_key": details.get("source_key"), "slot": operation.slot,
            "kind": operation.kind, "attempt": operation.attempt, "state": operation.state,
            "source_identity_verified": identity_valid, "historical_events_verified": bool(event_valid),
            "details": details, "operation_key": operation.operation_key,
            "ceiling_usd": str(operation.ceiling_usd),
            "events": [{"id": row.id, "kind": row.kind, "event_key": row.event_key,
                        "created_at": _utc(row.created_at).isoformat(), "details": row.details} for row in events],
        })
    state = {"owner_id": reservation.user_id, "reservation_id": reservation.id, "job_id": reservation.job_id,
             "project_id": reservation.project_id, "completed_at": _utc(job.completed_at).isoformat() if job and job.completed_at else None,
             "reservation_event_id": reserved.id if reserved else None,
             "outboxes": [(row.id, row.state, row.task_name, row.argument, row.attempts) for row in outboxes], "operations": evidence}
    return {"eligible": reason is None, "reason": reason or "eligible", "evidence": state}


def recorded_closure(session, reservation, job, project):
    audit = session.scalar(select(UsageEvent).where(
        UsageEvent.event_key == f"{AUDIT}:{reservation.id}", UsageEvent.user_id == reservation.user_id,
        UsageEvent.kind == AUDIT, UsageEvent.reference_id == reservation.id,
    ))
    if audit is None:
        return None
    current = snapshot(session, reservation, job, project)
    if not current["eligible"] or hash_payload(current["evidence"]) != audit.details.get("evidence_fingerprint"):
        return None
    return audit


def _target(owner_id, reservation_id):
    return {"owner_id": canonical_id(owner_id), "reservation_id": canonical_id(reservation_id)}


def _scope(session, target, *, locked):
    if locked:
        _, job, reservation = lock_reservation_scope(session, target["reservation_id"], owner_user_id=target["owner_id"])
    else:
        from app.db.models.ingestion_job import IngestionJob
        reservation = session.get(AnalysisReservation, target["reservation_id"])
        job = session.get(IngestionJob, reservation.job_id) if reservation else None
    if reservation is None or reservation.user_id != target["owner_id"]:
        raise OperatorDenied("LEGACY_IDENTITY_UNVERIFIED")
    return reservation, job, session.get(Project, reservation.project_id, populate_existing=True)


def preview_legacy(operator, owner_id, reservation_id):
    target = _target(owner_id, reservation_id)
    with database_session() as session:
        operator.authorize(session)
        reservation, job, project = _scope(session, target, locked=False)
        result = snapshot(session, reservation, job, project)
        prior = recorded_closure(session, reservation, job, project)
        result.update(action=ACTION, target=target, already_resolved=prior is not None)
        if result["eligible"] and prior is None:
            result.update(operator.issue(ACTION, target, hash_payload(result["evidence"]), database_now(session)))
    diagnostic("LEGACY_CLOSURE_PREVIEW", operator_id=operator.principal.user_id, reservation_id=reservation_id)
    return result


def apply_legacy(operator, owner_id, reservation_id, token, *, confirmation):
    target = _target(owner_id, reservation_id)
    if confirmation != ACTION:
        raise OperatorDenied("LEGACY_CONFIRMATION_REQUIRED")
    ticket = operator.ticket(token, ACTION, target)
    with database_session() as session:
        operator.authorize(session)
        reservation, job, project = _scope(session, target, locked=True)
        operator.authorize(session)
        require_fresh(session, ticket)
        current = snapshot(session, reservation, job, project)
        if hash_payload(current["evidence"]) != ticket["fingerprint"] or not current["eligible"]:
            raise OperatorDenied("STALE_PREVIEW")
        prior = session.scalar(select(UsageEvent).where(UsageEvent.event_key == f"{AUDIT}:{reservation.id}"))
        if prior is not None:
            if (prior.details.get("operator_id"), prior.details.get("request_id")) != (operator.principal.user_id, ticket["id"]):
                raise OperatorDenied("LEGACY_ALREADY_RESOLVED")
            return {"audit_id": prior.id, "replayed": True, "credit_delta": 0}
        operator.authorize(session)
        require_fresh(session, ticket)
        event(session, reservation.user_id, AUDIT, reservation.id, {
            "operator_id": operator.principal.user_id, "request_id": ticket["id"],
            "evidence_fingerprint": ticket["fingerprint"], "evidence": current["evidence"],
        })
        audit = recorded_closure(session, reservation, job, project)
        if audit is None:
            raise OperatorDenied("LEGACY_AUDIT_NOT_DURABLE")
    diagnostic("LEGACY_CLOSURE_RECORDED", operator_id=operator.principal.user_id, reservation_id=reservation_id)
    return {"audit_id": audit.id, "replayed": False, "credit_delta": 0}

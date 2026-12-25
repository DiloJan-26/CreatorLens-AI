"""Private settlement of one Supadata operation using reviewed external evidence."""

from datetime import datetime, UTC
import re

from sqlalchemy import select

from app.db.models.account import AnalysisReservation, DispatchOutbox, ProviderOperation
from app.db.models.ingestion_job import IngestionJob
from app.db.models.project import Project
from app.db.session import database_session
from app.services.account_usage import event
from app.services.execution_authority import _utc, database_now
from app.services.hash_service import hash_payload
from app.services.operator_access import OperatorDenied, canonical_id, diagnostic, require_fresh
from app.services.provider_settlement import (
    EXTERNAL_CLOSED, EXTERNAL_EVENT, OUTCOME_EVENT, EXTRACTION_KINDS,
    external_resolution, lock_provider_operation, operation_event,
)
from app.services.source_recovery import _matching_historical_source
from app.services.usage_reconciliation import _closed_execution, _has_conflict


ACTION = "record_external_provider_outcome"
_REFERENCE = re.compile(r"[A-Za-z0-9_.:-]{1,96}", re.ASCII)
_FIELDS = {
    "provider", "provider_account_ref", "support_case_ref", "source_key", "operation_created_at",
    "attempt", "confirmed_at", "outcome", "request_id", "response_status",
}


def _timestamp(value):
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None:
            raise ValueError
        return instant.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        raise OperatorDenied("EXTERNAL_EVIDENCE_INVALID") from None


def _reviewed_evidence(value):
    if not isinstance(value, dict) or value.keys() != _FIELDS or value["provider"] != "supadata":
        raise OperatorDenied("EXTERNAL_EVIDENCE_INVALID")
    for key in ("provider_account_ref", "support_case_ref"):
        if not isinstance(value[key], str) or not _REFERENCE.fullmatch(value[key]):
            raise OperatorDenied("EXTERNAL_EVIDENCE_INVALID")
    request, status = value["request_id"], value["response_status"]
    if (not isinstance(value["source_key"], str) or not re.fullmatch("[a-f0-9]{64}", value["source_key"])
            or type(value["attempt"]) is not int or value["attempt"] < 1
            or value["outcome"] not in ("ended", "not_received")
            or (value["outcome"] == "ended" and (
                not isinstance(request, str) or not _REFERENCE.fullmatch(request)
                or (status is not None and (type(status) is not int or not 200 <= status <= 599))
            ))
            or (value["outcome"] == "not_received" and (request is not None or status is not None))):
        raise OperatorDenied("EXTERNAL_EVIDENCE_INVALID")
    return dict(value, operation_created_at=_timestamp(value["operation_created_at"]).isoformat(),
                confirmed_at=_timestamp(value["confirmed_at"]).isoformat())


def _target(owner, reservation, operation):
    return dict(owner_id=canonical_id(owner), reservation_id=canonical_id(reservation),
                operation_id=canonical_id(operation))


def _snapshot(session, target, evidence, settings, *, locked):
    if locked:
        op, job, reservation = lock_provider_operation(session, target["operation_id"], owner_user_id=target["owner_id"])
    else:
        op = session.get(ProviderOperation, target["operation_id"])
        reservation = session.get(AnalysisReservation, op.reservation_id) if op else None
        job = session.get(IngestionJob, reservation.job_id) if reservation and reservation.job_id else None
    project = session.get(Project, reservation.project_id) if reservation else None
    if (op is None or job is None or project is None or op.kind not in EXTRACTION_KINDS
            or (op.reservation_id, op.user_id, op.project_id) != (target["reservation_id"], target["owner_id"], project.id)
            or (reservation.id, reservation.user_id, project.owner_user_id, job.project_id)
            != (op.reservation_id, op.user_id, op.user_id, project.id)):
        raise OperatorDenied("EXTERNAL_OPERATION_SCOPE_UNVERIFIED")
    details = op.provider_details or {}
    source = details.get("source_key")
    recorded_request = details.get("provider_request_id")
    if (details.get("provider") != "supadata" or source != evidence["source_key"]
            or not _matching_historical_source(op, project, op.user_id, source, settings)
            or evidence["attempt"] != op.attempt or _timestamp(evidence["operation_created_at"]) != _utc(op.created_at)
            or not _utc(op.created_at) <= _timestamp(evidence["confirmed_at"]) <= database_now(session)
            or (recorded_request is not None and recorded_request != evidence["request_id"])):
        raise OperatorDenied("EXTERNAL_EVIDENCE_MISMATCH")
    generation = details.get("execution_generation")
    admitted = operation_event(session, op, "extraction_admitted")
    started = operation_event(session, op, "extraction_started")
    outboxes = session.scalars(select(DispatchOutbox).where(
        DispatchOutbox.reservation_id == reservation.id,
    ).order_by(DispatchOutbox.id).limit(3).execution_options(populate_existing=True)).all()
    if (type(generation) is not int or not 0 < generation <= job.execution_generation
            or not _closed_execution(session, job, reservation, outboxes=outboxes) or not admitted or not started):
        raise OperatorDenied("EXTERNAL_EXECUTION_UNVERIFIED")
    if _has_conflict(session, op):
        raise OperatorDenied("EXTERNAL_OUTCOME_CONFLICT")
    prior = external_resolution(session, op, job) if op.state == EXTERNAL_CLOSED else None
    if prior is not None:
        return op, job, None, prior
    if (op.state != "needs_reconciliation" or details.get("response_status") is not None
            or operation_event(session, op, OUTCOME_EVENT) is not None
            or operation_event(session, op, EXTERNAL_EVENT) is not None):
        raise OperatorDenied("EXTERNAL_OPERATION_NOT_UNRESOLVED")
    fingerprint = hash_payload({
        "target": target, "job": job.id, "generation": job.execution_generation,
        "completed_at": _utc(job.completed_at).isoformat(), "reservation_state": reservation.state,
        "operation_key": op.operation_key, "kind": op.kind, "slot": op.slot,
        "operation_state": op.state, "details": details, "ceiling": str(op.ceiling_usd),
        "quantity": op.reserved_quantity, "evidence": evidence,
        "admitted_event": admitted.id, "dispatch_event": started.id,
        "outboxes": [(row.id, row.state, row.attempts) for row in outboxes],
    })
    return op, job, fingerprint, None


def preview_outcome(operator, owner, reservation, operation, evidence, settings):
    target = _target(owner, reservation, operation)
    evidence = _reviewed_evidence(evidence)
    with database_session() as session:
        operator.authorize(session)
        op, job, fingerprint, prior = _snapshot(session, target, evidence, settings, locked=False)
        result = dict(action=ACTION, target=target, project_id=op.project_id, job_id=job.id,
                      slot=op.slot, kind=op.kind, source_key=evidence["source_key"], outcome=evidence["outcome"],
                      support_case_ref=evidence["support_case_ref"], permitted=prior is None, reserved_usd=str(op.ceiling_usd),
                      expected_credit_delta=0, monetary_budget_delta_usd="0")
        if prior is None:
            result.update(operator.issue(ACTION, target, fingerprint, database_now(session), selection=evidence))
        else:
            result.update(reason="already_resolved", audit_id=prior.id)
    return result


def apply_outcome(operator, owner, reservation, operation, token, *, confirmation, settings):
    target = _target(owner, reservation, operation)
    if confirmation != ACTION:
        raise OperatorDenied("EXTERNAL_OUTCOME_CONFIRMATION_REQUIRED")
    ticket = operator.ticket(token, ACTION, target)
    evidence = _reviewed_evidence(ticket["selection"])
    with database_session() as session:
        operator.authorize(session)
        op, job, fingerprint, prior = _snapshot(session, target, evidence, settings, locked=True)
        operator.authorize(session)
        require_fresh(session, ticket)
        if prior is not None:
            if (prior.details.get("preview_id"), prior.details.get("operator_id")) != (
                ticket["id"], operator.principal.user_id,
            ):
                raise OperatorDenied("EXTERNAL_OPERATION_ALREADY_RESOLVED")
            return dict(audit_id=prior.id, state=EXTERNAL_CLOSED, replayed=True)
        if fingerprint != ticket["fingerprint"]:
            raise OperatorDenied("STALE_PREVIEW")
        event(session, op.user_id, EXTERNAL_EVENT, op.id, {
            **target, "operator_id": operator.principal.user_id, "preview_id": ticket["id"],
            "project_id": op.project_id, "job_id": job.id, "slot": op.slot, "kind": op.kind,
            "operation_key": op.operation_key, "attempt": op.attempt,
            "prior_state": op.state, "fingerprint": fingerprint, "evidence": evidence,
        })
        op.state = EXTERNAL_CLOSED
        session.flush()
        audit = external_resolution(session, op, job)
        if audit is None:
            raise OperatorDenied("EXTERNAL_OUTCOME_AUDIT_CONFLICT")
        result = dict(audit_id=audit.id, state=EXTERNAL_CLOSED, replayed=False)
    diagnostic("EXTERNAL_PROVIDER_OUTCOME_RECORDED", reservation_id=target["reservation_id"],
               provider_operation_id=target["operation_id"], operator_audit_id=result["audit_id"])
    return result

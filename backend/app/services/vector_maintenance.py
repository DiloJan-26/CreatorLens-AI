"""Inspect and delete only bounded points from permanently retired worker namespaces."""

from datetime import timedelta
from uuid import UUID

from qdrant_client.models import FieldCondition, Filter, FilterSelector, HasIdCondition, MatchValue, WriteOrdering
from sqlalchemy import select

from app.core.config import get_settings
from app.db.models.account import AnalysisReservation, DispatchOutbox, UsageEvent
from app.db.models.content_item import ContentItem
from app.db.models.evidence_chunk import EvidenceChunk
from app.db.models.extraction_receipt import ExtractionReceipt
from app.db.models.ingestion_job import IngestionJob
from app.db.models.metadata_snapshot import MetadataSnapshot
from app.db.models.project import Project
from app.db.repositories.retired_vectors import RETIRED_NAMESPACE, RETIRED_POINT, lock_vector_publications
from app.db.session import database_session
from app.services import maintenance_coordination as coordination
from app.services.account_usage import event
from app.services.execution_authority import _utc, database_now, execution_publication_id, lock_job_scope
from app.services.hash_service import hash_payload
from app.services.operator_access import OperatorDenied, canonical_id, diagnostic, require_fresh
from app.services.qdrant_service import get_qdrant_client
from app.services.usage_reconciliation import _closed_execution


ACTION = "delete_retired_vectors"
INTENT = "operator_vector_intent"
RESULT = "operator_vector_result"
GRACE = timedelta(hours=24)
LIMIT = 20
FIELDS = ["project_id", "publication_id", "content_id", "slot", "chunk_id"]


def _target(owner_id, project_id, job_id, generation, namespace):
    owner_id, project_id, job_id, namespace = map(canonical_id, (owner_id, project_id, job_id, namespace))
    if type(generation) is not int or not 1 <= generation <= 2**63 - 1:
        raise OperatorDenied("VECTOR_GENERATION_REQUIRED")
    if namespace != execution_publication_id(job_id, generation):
        raise OperatorDenied("VECTOR_NAMESPACE_MISMATCH")
    settings = get_settings()
    if not settings.qdrant_url:
        raise OperatorDenied("VECTOR_STORE_REQUIRED")
    return {
        "owner_id": owner_id, "project_id": project_id, "job_id": job_id, "generation": generation,
        "publication_id": namespace, "collection": settings.qdrant_collection,
        "store": hash_payload(settings.qdrant_url),
    }


def _state(session, target, *, lock=False):
    project_id, owner = target["project_id"], target["owner_id"]
    if lock:
        job, reservation = lock_job_scope(session, target["job_id"], owner_user_id=owner)
    else:
        job = session.get(IngestionJob, target["job_id"])
        reservations = session.scalars(select(AnalysisReservation).where(
            AnalysisReservation.job_id == target["job_id"], AnalysisReservation.user_id == owner,
            AnalysisReservation.project_id == project_id,
        ).limit(2)).all()
        reservation = reservations[0] if len(reservations) == 1 else None
    project = session.get(Project, project_id, with_for_update=lock, populate_existing=True)
    if project is None or project.owner_user_id != owner or job is None or job.project_id != project_id:
        raise OperatorDenied("VECTOR_SCOPE_UNVERIFIED")
    if reservation is None or reservation.project_id != project_id or reservation.job_id != job.id:
        raise OperatorDenied("VECTOR_SCOPE_UNVERIFIED")

    publication_ref = session.scalar(select(EvidenceChunk.id).where(
        EvidenceChunk.publication_id == target["publication_id"],
    ).limit(1))
    outboxes = session.scalars(select(DispatchOutbox).where(
        DispatchOutbox.reservation_id == reservation.id,
    ).limit(3)).all()
    index_outbox = next((row for row in outboxes if row.id == f"index:{job.id}"), None)
    rows = session.execute(select(
        ExtractionReceipt.slot, ContentItem.id, ExtractionReceipt.source_fingerprint,
    ).join(MetadataSnapshot, MetadataSnapshot.id == ExtractionReceipt.snapshot_id).join(
        ContentItem, ContentItem.id == MetadataSnapshot.content_item_id,
    ).where(
        ExtractionReceipt.job_id == job.id, ExtractionReceipt.reservation_id == reservation.id,
        ExtractionReceipt.execution_generation == job.extraction_generation,
        MetadataSnapshot.project_id == project_id, ContentItem.project_id == project_id,
        ContentItem.slot == ExtractionReceipt.slot,
    ).order_by(ExtractionReceipt.slot).limit(3)).all()
    retired_at = _utc(job.completed_at) if job.status == "FAILED" and job.completed_at else None
    reason = "eligible"
    if publication_ref is not None:
        reason = "currently_referenced"
    elif (job.status in {"READY", "PARTIAL_READY"} or job.index_publication_digest is not None
          or reservation.state == "completed" or reservation.completion_mode is not None):
        reason = "published_or_rollback_protected"
    elif job.status != "FAILED" or job.lease_expires_at is not None:
        reason = "live_or_recoverable"
    elif (retired_at is None or not _closed_execution(session, job, reservation, outboxes=outboxes)
          or index_outbox is None or index_outbox.state != "claimed"
          or retired_at < max(_utc(job.created_at), _utc(index_outbox.created_at))
          or job.extraction_generation is None
          or not job.extraction_generation < target["generation"] <= job.execution_generation
          or [row.slot for row in rows] != ["content_1", "content_2"]):
        reason = "retirement_lineage_unverified"
    elif database_now(session) < retired_at + GRACE:
        reason = "retirement_grace"
    return {
        "reason": reason, "job_status": job.status, "durable_generation": job.execution_generation,
        "extraction_generation": job.extraction_generation, "reservation_id": reservation.id,
        "retired_at": retired_at.isoformat() if retired_at else None,
        "grace_until": (retired_at + GRACE).isoformat() if retired_at else None,
        "retention_hours": 24,
        "receipt_contents": {row.slot: {"content_id": row.id, "fingerprint": row.source_fingerprint} for row in rows},
    }


def _scope_filter(target, point_ids=None):
    conditions = [FieldCondition(key=key, match=MatchValue(value=target[key]))
                  for key in ("project_id", "publication_id")]
    if point_ids is not None:
        conditions.append(HasIdCondition(has_id=point_ids))
    return Filter(must=conditions)


def _points(session, target, state, records):
    ids = [str(row.id) for row in records]
    referenced = set(session.scalars(select(EvidenceChunk.qdrant_point_id).where(
        EvidenceChunk.qdrant_point_id.in_(ids),
    ).distinct()).all())
    candidates = []
    for record in records:
        identifier = str(record.id)
        payload = record.payload or {}
        item = {"id": identifier, "content_id": payload.get("content_id"),
                "slot": payload.get("slot"), "chunk_id": payload.get("chunk_id")}
        reason = state["reason"]
        try:
            canonical_id(identifier)
            canonical_id(item["content_id"])
            canonical_id(item["chunk_id"])
            valid = (UUID(identifier).version == 5 and payload.get("project_id") == target["project_id"]
                     and payload.get("publication_id") == target["publication_id"]
                     and state["receipt_contents"].get(item["slot"], {}).get("content_id") == item["content_id"])
        except (OperatorDenied, TypeError):
            valid = False
        if identifier in referenced:
            reason = "currently_referenced"
        elif not valid and reason == "eligible":
            reason = "point_identity_unverified"
        # Never let arbitrary stored payload strings become part of an audit or preview.
        if not valid:
            item = {"id": identifier} if isinstance(record.id, str) and len(identifier) <= 36 else {"id": None}
        candidates.append(dict(item, reason=reason))
    return candidates


def _safe_cursor(value):
    if value is None:
        return None
    return canonical_id(value) if isinstance(value, str) else None


def preview_vectors(operator, owner_id, project_id, job_id, generation, namespace, *, offset=None):
    target = _target(owner_id, project_id, job_id, generation, namespace)
    if offset is not None:
        canonical_id(offset)
    with database_session() as session:
        operator.authorize(session)
        _state(session, target)
    try:
        points, next_offset = get_qdrant_client().scroll(
            collection_name=target["collection"], scroll_filter=_scope_filter(target), limit=LIMIT,
            offset=offset, with_payload=FIELDS, with_vectors=False, consistency="all",
        )
    except Exception as exc:
        diagnostic("VECTOR_PREVIEW_UNAVAILABLE", exc=exc, project_id=project_id, publication_id=namespace)
        raise OperatorDenied("VECTOR_STORE_UNAVAILABLE") from None
    if len(points) > LIMIT:
        raise OperatorDenied("VECTOR_PAGE_BOUND_EXCEEDED")
    with database_session() as session:
        operator.authorize(session)
        state = _state(session, target)
        candidates = _points(session, target, state, points)
        approved = sorted((point for point in candidates if point["reason"] == "eligible"), key=lambda item: item["id"])
        result = {"action": ACTION, "target": target, "retirement": state, "points": candidates,
                  "eligible_ids": [item["id"] for item in approved], "next_offset": _safe_cursor(next_offset)}
        fingerprint = hash_payload([state, approved])
        result["fingerprint"] = fingerprint
        if approved:
            result.update(operator.issue(ACTION, target, fingerprint, database_now(session), selection=approved))
    diagnostic("VECTOR_PREVIEW_GENERATED" if approved else "VECTOR_CANDIDATES_PROTECTED",
               operator_id=operator.principal.user_id, project_id=project_id, job_id=job_id, publication_id=namespace)
    return result


def _audit(session, kind, reference):
    return session.scalar(select(UsageEvent).where(UsageEvent.event_key == f"{kind}:{reference}"))


def _existing_result(session, operator, target, ticket):
    intent = _audit(session, INTENT, ticket["id"])
    if intent is None:
        return None
    if (intent.user_id != target["owner_id"] or intent.details.get("operator_id") != operator.principal.user_id
            or intent.details.get("fingerprint") != ticket["fingerprint"] or intent.details.get("target") != target):
        raise OperatorDenied("VECTOR_CLEANUP_CONFLICT")
    outcome = _audit(session, RESULT, ticket["id"])
    if outcome is None:
        return {"status": "intent_recorded_outcome_unknown", "audit_id": intent.id, "replayed": True}
    return dict(outcome.details["outcome"], audit_id=intent.id, outcome_audit_id=outcome.id, replayed=True)


def _persist_fence(session, kind, reference, target, retired_at):
    details = {"project_id": target["project_id"], "publication_id": target["publication_id"],
               "job_id": target["job_id"], "generation": target["generation"], "retired_at": retired_at}
    row = _audit(session, kind, reference)
    if row is None:
        event(session, target["owner_id"], kind, reference, details)
        row = _audit(session, kind, reference)
    if row is None or row.details != details or row.user_id != target["owner_id"]:
        raise OperatorDenied("RETIREMENT_FENCE_CONFLICT")


def _record_intent(operator, target, ticket, points):
    with database_session() as session:
        operator.authorize(session)
        state = _state(session, target, lock=True)
        prior = _existing_result(session, operator, target, ticket)
        if prior is not None:
            return None, prior
        require_fresh(session, ticket)
        lock_vector_publications(session, retire=True)
        # A writer for a different project may have committed a link while we waited.
        state = _state(session, target)
        approved = sorted(_points(session, target, state, points), key=lambda item: item["id"] or "")
        if (not approved or any(item["reason"] != "eligible" for item in approved)
                or approved != ticket["selection"] or hash_payload([state, approved]) != ticket["fingerprint"]):
            raise OperatorDenied("STALE_OR_PROTECTED_VECTOR_PREVIEW")
        operator.authorize(session)
        require_fresh(session, ticket)
        point_ids = [item["id"] for item in approved]
        _persist_fence(session, RETIRED_NAMESPACE, target["publication_id"], target, state["retired_at"])
        for identifier in point_ids:
            _persist_fence(session, RETIRED_POINT, identifier, target, state["retired_at"])
        event(session, target["owner_id"], INTENT, ticket["id"], {
            "target": target, "operator_id": operator.principal.user_id, "point_ids": point_ids,
            "fingerprint": ticket["fingerprint"], "reason": "terminal_never_published_after_grace",
        })
        intent = _audit(session, INTENT, ticket["id"])
        if intent is None or intent.details["point_ids"] != point_ids:
            raise OperatorDenied("VECTOR_INTENT_NOT_DURABLE")
        return intent.id, None


def _delete_and_verify(client, target, point_ids, lease):
    if not coordination.active(lease):
        return {"status": "not_sent", "acknowledgement": "not_sent", "confirmed_absent": [], "unconfirmed_ids": point_ids}
    acknowledgement = "unknown"
    try:
        response = client.delete(collection_name=target["collection"],
                                 points_selector=FilterSelector(filter=_scope_filter(target, point_ids)),
                                 wait=True, ordering=WriteOrdering.STRONG)
        acknowledgement = "completed" if getattr(response.status, "value", None) == "completed" else "unknown"
    except Exception as exc:
        diagnostic("VECTOR_DELETE_ACK_UNCERTAIN", exc=exc, project_id=target["project_id"],
                   publication_id=target["publication_id"])
    try:
        remaining = client.retrieve(collection_name=target["collection"], ids=point_ids,
                                    with_payload=False, with_vectors=False, consistency="all")
        present = {str(point.id) for point in remaining}
        if not present.issubset(point_ids):
            raise ValueError("Unexpected vector readback identity.")
        absent = [identifier for identifier in point_ids if identifier not in present]
        return {"status": "confirmed_absent" if not present else "partial_or_unconfirmed",
                "acknowledgement": acknowledgement, "confirmed_absent": absent, "unconfirmed_ids": sorted(present)}
    except Exception as exc:
        diagnostic("VECTOR_READBACK_UNCERTAIN", exc=exc, project_id=target["project_id"],
                   publication_id=target["publication_id"])
        return {"status": "outcome_unknown", "acknowledgement": acknowledgement,
                "confirmed_absent": [], "unconfirmed_ids": point_ids}


def _finalize(target, ticket, intent_id, outcome):
    try:
        with database_session() as session:
            intent = _audit(session, INTENT, ticket["id"])
            if intent is None or intent.id != intent_id:
                raise OperatorDenied("VECTOR_INTENT_NOT_DURABLE")
            event(session, target["owner_id"], RESULT, ticket["id"], {"intent_id": intent_id, "outcome": outcome})
            result = _audit(session, RESULT, ticket["id"])
            if result is None or result.details["intent_id"] != intent_id:
                raise OperatorDenied("VECTOR_OUTCOME_NOT_DURABLE")
            return dict(outcome, audit_id=intent_id, outcome_audit_id=result.id, replayed=False)
    except Exception as exc:
        diagnostic("VECTOR_OUTCOME_WRITE_FAILED", exc=exc, project_id=target["project_id"],
                   publication_id=target["publication_id"], operator_audit_id=intent_id)
        return {"status": "intent_recorded_outcome_unknown", "audit_id": intent_id, "replayed": False}


def apply_vectors(operator, owner_id, project_id, job_id, generation, namespace, token, *, confirmation):
    if confirmation != ACTION:
        raise OperatorDenied("VECTOR_CONFIRMATION_REQUIRED")
    target = _target(owner_id, project_id, job_id, generation, namespace)
    ticket = operator.ticket(token, ACTION, target)
    selected = ticket["selection"]
    if not isinstance(selected, list) or not 1 <= len(selected) <= LIMIT:
        raise OperatorDenied("VECTOR_PREVIEW_REQUIRED")
    point_ids = [canonical_id(item["id"]) for item in selected]
    if len(set(point_ids)) != len(point_ids):
        raise OperatorDenied("VECTOR_PREVIEW_REQUIRED")
    with database_session() as session:
        operator.authorize(session)
        state = _state(session, target)
        prior = _existing_result(session, operator, target, ticket)
        if prior is not None:
            return prior
        require_fresh(session, ticket)
        if state["reason"] != "eligible":
            raise OperatorDenied("STALE_OR_PROTECTED_VECTOR_PREVIEW")
    lease, _ = coordination.acquire("vector:" + namespace)
    if lease is None:
        raise OperatorDenied("VECTOR_CLEANUP_BUSY")
    try:
        try:
            client = get_qdrant_client()
            points = client.retrieve(collection_name=target["collection"], ids=point_ids,
                                     with_payload=FIELDS, with_vectors=False, consistency="all")
        except Exception as exc:
            diagnostic("VECTOR_PRECHECK_UNAVAILABLE", exc=exc, project_id=project_id, publication_id=namespace)
            raise OperatorDenied("VECTOR_STORE_UNAVAILABLE") from None
        if not coordination.active(lease):
            raise OperatorDenied("VECTOR_CLEANUP_AUTHORITY_EXPIRED")
        intent_id, prior = _record_intent(operator, target, ticket, points)
        if prior is not None:
            return prior
        diagnostic("VECTOR_CLEANUP_AUTHORIZED", operator_id=operator.principal.user_id, job_id=job_id,
                   project_id=project_id, publication_id=namespace, operator_audit_id=intent_id)
        try:
            outcome = _delete_and_verify(client, target, point_ids, lease)
        except Exception as exc:
            diagnostic("VECTOR_CLEANUP_UNCERTAIN", exc=exc, project_id=project_id,
                       publication_id=namespace, operator_audit_id=intent_id)
            outcome = {"status": "outcome_unknown", "acknowledgement": "unknown",
                       "confirmed_absent": [], "unconfirmed_ids": point_ids}
        result = _finalize(target, ticket, intent_id, outcome)
        diagnostic("VECTOR_CLEANUP_" + result["status"].upper(), operator_id=operator.principal.user_id,
                   job_id=job_id, project_id=project_id, publication_id=namespace, operator_audit_id=intent_id)
        return result
    finally:
        try:
            coordination.finish(lease, cooldown_seconds=0)
        except Exception as exc:
            diagnostic("VECTOR_COORDINATION_RELEASE_FAILED", exc=exc, publication_id=namespace)

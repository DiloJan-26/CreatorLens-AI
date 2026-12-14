"""Exercise bounded vector cleanup against isolated in-memory Qdrant."""

from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointIdsList, PointStruct, VectorParams
from sqlalchemy import select

from app.db.models.account import UsageEvent
from app.db.repositories import storage_repository as storage
from app.db.repositories.evidence_chunk_repository import EvidenceChunkRepository
from app.rag.index_compatibility import point_payload
from app.services import execution_authority as authority, maintenance_coordination, operator_access, vector_maintenance as vectors
from app.services.operator_access import OperatorDenied
from tests.extraction_receipt_fixtures import owned_chunk
from tests.unit.test_bounded_extraction import owned, unclaimed
from tests.unit.test_execution_authority import local_boundaries, move_to_index
from tests.unit.test_execution_recovery import claim_index
from tests.unit.test_operator_credit import operator_env, private


COLLECTION = "isolated_vectors"


@pytest.fixture
def vector_case(db_session, owned, local_boundaries, operator_env, monkeypatch):
    principal, project, reservation, job, _ = owned
    move_to_index(db_session, job, reservation)
    claim = claim_index(db_session, owned)
    chunks = [owned_chunk(claim, slot) for slot in ("content_1", "content_2")]
    client = QdrantClient(":memory:")
    client.create_collection(COLLECTION, vectors_config=VectorParams(size=2, distance=Distance.COSINE))
    client.upsert(COLLECTION, points=[PointStruct(id=chunk.qdrant_point_id, vector=[1, 0], payload={
        **point_payload(chunk), "text": "private transcript never returned",
    }) for chunk in chunks])
    monkeypatch.setattr(vectors, "get_qdrant_client", lambda: client)
    monkeypatch.setattr(vectors, "get_settings", lambda: SimpleNamespace(qdrant_url="https://synthetic.example",
                                                                       qdrant_collection=COLLECTION))
    clock = SimpleNamespace(now=authority.database_now(db_session))
    for module in (vectors, operator_access, maintenance_coordination):
        monkeypatch.setattr(module, "database_now", lambda _: clock.now)
    yield SimpleNamespace(operator=operator_env, principal=principal, project=project, reservation=reservation,
                          job=job, claim=claim, chunks=chunks, client=client, clock=clock,
                          scope=(principal.user_id, project, job.id, claim.generation, claim.publication_id))
    client.close()


def retire(session, case, *, hours=25):
    assert authority.invalidate_execution(session, case.claim)
    case.clock.now = authority._utc(case.job.completed_at) + timedelta(hours=hours)
    case.operator = replace(case.operator, expires_at=int(case.clock.now.timestamp()) + 900)
    session.flush()


def preview(case, **kwargs):
    with private():
        return vectors.preview_vectors(case.operator, *case.scope, **kwargs)


def apply(case, token, *, confirmation=vectors.ACTION):
    with private():
        return vectors.apply_vectors(case.operator, *case.scope, token, confirmation=confirmation)


def ids(case):
    points, _ = case.client.scroll(COLLECTION, limit=100, with_vectors=False, with_payload=False)
    return {point.id for point in points}


def test_exact_retired_points_deleted_and_links_cannot_be_reintroduced(db_session, vector_case, monkeypatch):
    case = vector_case
    retire(db_session, case)
    extra = str(uuid4())
    case.client.upsert(COLLECTION, points=[PointStruct(id=extra, vector=[0, 1],
                       payload={"project_id": case.project, "publication_id": str(uuid4())})])
    selected = {chunk.qdrant_point_id for chunk in case.chunks}
    prior_events = db_session.scalars(select(UsageEvent.id)).all()
    result = preview(case)
    assert result["retirement"]["reason"] == "eligible" and set(result["eligible_ids"]) == selected
    assert "private transcript" not in json.dumps(result)
    assert ids(case) == selected | {extra} and db_session.scalars(select(UsageEvent.id)).all() == prior_events
    calls = []
    delete = case.client.delete

    def guarded(*args, **kwargs):
        assert not db_session.in_nested_transaction()
        assert db_session.scalar(select(UsageEvent.id).where(UsageEvent.kind == vectors.INTENT)) is not None
        calls.append(kwargs["points_selector"])
        return delete(*args, **kwargs)

    monkeypatch.setattr(case.client, "delete", guarded)
    done = apply(case, result["preview"])
    assert done["status"] == "confirmed_absent" and set(done["confirmed_absent"]) == selected
    assert ids(case) == {extra} and len(calls) == 1
    assert set(calls[0].filter.must[-1].has_id) == selected
    assert apply(case, result["preview"])["replayed"] and len(calls) == 1
    with pytest.raises(ValueError, match="Retired vector"), db_session.begin_nested():
        EvidenceChunkRepository(db_session).replace(case.project, case.chunks)


@pytest.mark.parametrize(("stage", "reason"), [
    ("live", "live_or_recoverable"),
    ("recoverable", "live_or_recoverable"),
    ("grace", "retirement_grace"),
    ("rollback", "published_or_rollback_protected"),
    ("current", "currently_referenced"),
    ("legacy", "retirement_lineage_unverified"),
])
def test_protected_namespaces_do_not_get_deletion_tickets(db_session, vector_case, stage, reason):
    case = vector_case
    if stage in {"rollback", "current"}:
        with authority.execution_scope(case.claim):
            assert storage.publish_rag_index(case.project, case.chunks, [])
    if stage in {"rollback", "current", "grace", "legacy"}:
        retire(db_session, case, hours=2 if stage == "grace" else 25)
    if stage == "rollback":
        with authority.execution_scope(None):
            storage.replace_rag_chunks(case.project, [])
    if stage == "legacy":
        case.job.extraction_generation = None
    if stage == "recoverable":
        case.job.status = "CHUNKING"
        case.job.lease_expires_at = None
    db_session.flush()
    result = preview(case)
    assert result["retirement"]["reason"] == reason
    assert not result["eligible_ids"] and "preview" not in result
    assert len(ids(case)) == 2


def test_wrong_project_and_stale_payload_do_not_delete(db_session, vector_case, monkeypatch):
    case = vector_case
    retire(db_session, case)
    point = case.chunks[0]
    scroll = case.client.scroll
    with monkeypatch.context() as patch:
        patch.setattr(case.client, "scroll", lambda **_: ([SimpleNamespace(
            id=point.qdrant_point_id, payload={**point_payload(point), "project_id": str(uuid4())},
        )], None))
        wrong = preview(case)
        assert wrong["points"][0]["reason"] == "point_identity_unverified" and not wrong["eligible_ids"]
    assert case.client.scroll == scroll
    ticket = preview(case)["preview"]
    with pytest.raises(OperatorDenied, match="VECTOR_CONFIRMATION_REQUIRED"):
        apply(case, ticket, confirmation="wrong")
    case.client.set_payload(COLLECTION, payload={"project_id": str(uuid4())}, points=[point.qdrant_point_id])
    with pytest.raises(OperatorDenied, match="STALE_OR_PROTECTED_VECTOR_PREVIEW"):
        apply(case, ticket)
    assert len(ids(case)) == 2


@pytest.mark.parametrize("failure", ["broker_timeout", "partial", "readback", "audit", "intent"])
def test_cleanup_failures_are_truthful_and_never_repeat_same_intent(db_session, vector_case, monkeypatch, failure):
    case = vector_case
    retire(db_session, case)
    ticket = preview(case)["preview"]
    delete = case.client.delete
    retrieve = case.client.retrieve
    event = vectors.event
    sends = []
    reads = []

    def send(*args, **kwargs):
        sends.append(1)
        if failure == "broker_timeout":
            raise TimeoutError("synthetic vector timeout")
        if failure == "partial":
            kwargs["points_selector"] = PointIdsList(points=[case.chunks[0].qdrant_point_id])
        return delete(*args, **kwargs)

    def read(*args, **kwargs):
        reads.append(1)
        if failure == "readback" and len(reads) > 1:
            raise TimeoutError("synthetic readback timeout")
        return retrieve(*args, **kwargs)

    def write(session, user_id, kind, reference, details=None):
        if (failure, kind) in {("intent", vectors.INTENT), ("audit", vectors.RESULT)}:
            raise RuntimeError("synthetic audit failure")
        return event(session, user_id, kind, reference, details)

    monkeypatch.setattr(case.client, "delete", send)
    monkeypatch.setattr(case.client, "retrieve", read)
    monkeypatch.setattr(vectors, "event", write)
    if failure == "intent":
        with pytest.raises(RuntimeError, match="synthetic audit failure"):
            apply(case, ticket)
        assert not sends and len(ids(case)) == 2
        assert db_session.scalar(select(UsageEvent.id).where(UsageEvent.kind.like("operator_vector%"))) is None
        return
    outcome = apply(case, ticket)
    assert outcome["status"] == {
        "broker_timeout": "partial_or_unconfirmed", "partial": "partial_or_unconfirmed",
        "readback": "outcome_unknown", "audit": "intent_recorded_outcome_unknown",
    }[failure]
    if failure == "partial":
        assert outcome["confirmed_absent"] == [case.chunks[0].qdrant_point_id]
    if failure == "broker_timeout":
        assert outcome["acknowledgement"] == "unknown" and not outcome["confirmed_absent"]
    assert apply(case, ticket)["replayed"] and sends == [1]
    assert db_session.scalar(select(UsageEvent.id).where(UsageEvent.kind == "operator_vector_retired_namespace"))


def test_pagination_is_bounded_and_new_reference_makes_preview_stale(db_session, vector_case, monkeypatch):
    case = vector_case
    retire(db_session, case)
    monkeypatch.setattr(vectors, "LIMIT", 1)
    first = preview(case)
    second = preview(case, offset=first["next_offset"])
    assert len(first["eligible_ids"]) == len(second["eligible_ids"]) == 1
    assert first["eligible_ids"] != second["eligible_ids"]
    point = next(chunk for chunk in case.chunks if chunk.qdrant_point_id == first["eligible_ids"][0])
    EvidenceChunkRepository(db_session).replace(case.project, [point])
    with pytest.raises(OperatorDenied, match="STALE_OR_PROTECTED_VECTOR_PREVIEW"):
        apply(case, first["preview"])
    assert len(ids(case)) == 2

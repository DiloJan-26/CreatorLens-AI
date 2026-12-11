"""Offline execution boundaries. PostgreSQL races run in the integration gate."""

from dataclasses import replace
from datetime import timedelta
from uuid import UUID

import pytest
from celery.exceptions import Reject

from app.db.models.account import BudgetAccount, DispatchOutbox, ProviderOperation
from app.db.models.evidence_chunk import EvidenceChunk
from app.db.repositories import storage_repository as storage
from app.extraction import accounting
from app.models.rag import OwnedIndexChunk
from app.models.video import VideoMetadata
from app.rag.index_compatibility import manifest_point_ids, point_payload, published_point_ids
from app.schemas.ingestion import IngestionJobStatus as Status
from app.services import execution_authority as authority
from app.workers import job_runtime, owned_execution
from tests.extraction_receipt_fixtures import owned_chunk, persist_slot
from tests.integration.execution_race_cases import assert_claim_invalidation_outcome
from tests.unit.test_bounded_extraction import admit, owned, unclaimed  # noqa: F401


def _assert_publication_identifiers(records):
    fields = {"chunk_id": "id", "qdrant_point_id": "qdrant_point_id", "publication_id": "publication_id"}
    columns = EvidenceChunk.__table__.columns
    assert {field: {len(row[field]) for row in records} for field in fields} == {
        field: {columns[column].type.length} for field, column in fields.items()
    }
    for field in fields:
        assert all(str(UUID(row[field], version=5)) == row[field] for row in records)
    for field in ("chunk_id", "qdrant_point_id"):
        assert len({row[field] for row in records}) == len(records)


@pytest.fixture
def local_boundaries(db_session, monkeypatch):
    from contextlib import contextmanager

    @contextmanager
    def database():
        with db_session.begin_nested():
            yield db_session

    for module in (storage, owned_execution, job_runtime, authority):
        monkeypatch.setattr(module, "database_session", database)
    monkeypatch.setattr("app.workers.dispatch_outbox.dispatch", lambda **_: 1)


@pytest.mark.parametrize("first", ["invalidation", "claim"])
def test_claim_and_invalidation_committed_orderings(db_session, unclaimed, local_boundaries, monkeypatch, first):
    principal, project, reservation, job, config = unclaimed
    identity = authority.ExecutionClaim(job.id, project, reservation.id, principal.user_id, "extraction", 0)
    db_session.commit()
    deadline = job.execution_deadline_at
    now = authority.database_now(db_session)
    monkeypatch.setattr(authority, "database_now", lambda _: now)
    config.ingestion_extraction_lease_seconds = 120
    monkeypatch.setattr(owned_execution, "get_settings", lambda: config)
    callbacks = []

    @owned_execution.owned_task("extraction")
    def worker(_):
        claim = authority.current_execution.get()
        callbacks.append(claim)
        return claim

    def revoke():
        result = authority.invalidate_execution(db_session, identity)
        db_session.commit()
        return result

    if first == "invalidation":
        invalidated = revoke()
        started = worker(identity.job_id)
        assert invalidated is True
    else:
        started = worker(identity.job_id)
        db_session.commit()
        invalidated = revoke()
        assert invalidated is False
        assert worker(identity.job_id) == {"status": "deduplicated"}
    assert revoke() is False
    db_session.expire_all()
    stored = assert_claim_invalidation_outcome(db_session, identity, deadline, started, invalidated, callbacks)
    if first == "claim":
        assert authority._utc(stored.lease_expires_at) == min(
            authority._utc(deadline), now + timedelta(seconds=120),
        )


def test_queue_exact_expiry_cannot_claim(db_session, unclaimed, monkeypatch, local_boundaries):
    _, _, reservation, job, _ = unclaimed
    monkeypatch.setattr(authority, "database_now", lambda _: authority._utc(job.lease_expires_at))
    worker = owned_execution.owned_task("extraction")(lambda job_id: pytest.fail("Expired work executed"))
    with pytest.raises(Reject):
        worker(job.id)
    assert job.status == "PENDING" and job.execution_generation == 0
    assert db_session.get(DispatchOutbox, job.id).state == "pending"
    assert reservation.state == "reserved"


@pytest.mark.parametrize("mismatch", ["task", "argument", "reservation", "phase", "legacy"])
def test_claim_requires_correct_phase_and_durable_outbox(db_session, unclaimed, local_boundaries, mismatch):
    _, _, reservation, job, _ = unclaimed
    outbox = db_session.get(DispatchOutbox, job.id)
    if mismatch == "task":
        outbox.task_name = "creatorlens.index_project"
    elif mismatch == "argument":
        outbox.argument = "wrong-job"
    elif mismatch == "reservation":
        from tests.unit.test_account_entitlements import account, project
        from app.services.account_usage import reserve
        owner = account(db_session)
        other, _ = reserve(db_session, owner, project(db_session, owner), "other-reservation")
        outbox.reservation_id = other.id
    elif mismatch == "phase":
        job.status = "CHUNKING"
    else:
        outbox.state = "sent"
        job.lease_expires_at = job.execution_deadline_at = None
    db_session.flush()
    worker = owned_execution.owned_task("extraction")(lambda job_id: pytest.fail("Invalid claim executed"))
    with pytest.raises(Reject):
        worker(job.id)
    assert job.execution_generation == 0 and reservation.state == "reserved"
    assert outbox.state != "claimed"


def move_to_index(db_session, job, reservation):
    persist_slot(job.project_id, "content_1")
    persist_slot(job.project_id, "content_2")
    owned_execution.queue_index(reservation.id, job.id)
    return db_session.get(DispatchOutbox, f"index:{job.id}")


def test_index_claim_uses_its_own_outbox_and_caps_deadline(db_session, owned, local_boundaries, monkeypatch):
    _, _, reservation, job, _ = owned
    old = authority.current_execution.get()
    deadline = authority._utc(job.execution_deadline_at)
    outbox = move_to_index(db_session, job, reservation)
    assert job.lease_expires_at is None
    with pytest.raises(authority.ExecutionRejected):
        authority.fence(db_session, old, "late_extraction")
    with pytest.raises(ValueError, match="assigned only once"):
        authority.initialize_deadlines(db_session, job, owned[-1])
    monkeypatch.setattr(authority, "database_now", lambda _: deadline - timedelta(seconds=1))
    observed = []

    @owned_execution.owned_task("index")
    def worker(job_id):
        observed.append(authority.current_execution.get())
        assert job.status == "EMBEDDING"
        return {"status": "started"}

    assert worker(job.id) == {"status": "started"}
    assert worker(job.id) == {"status": "deduplicated"}
    with authority.execution_scope(None):
        duplicate = owned_execution.owned_task("extraction")(lambda job_id: pytest.fail("Extraction restarted"))
        assert duplicate(job.id) == {"status": "deduplicated"}
    assert len(observed) == 1 and observed[0].generation == old.generation + 1
    assert observed[0].outbox_id == outbox.id and outbox.state == "claimed"
    assert authority._utc(job.lease_expires_at) == authority._utc(job.execution_deadline_at) == deadline
    with authority.execution_scope(observed[0]):
        monkeypatch.setattr(authority, "database_now", lambda _: deadline)
        with pytest.raises(authority.ExecutionRejected, match="no longer authorized"):
            job_runtime.transition_job(job.id, Status.INDEXING)
    assert job.status == "EMBEDDING"


def test_stale_authority_blocks_stage_source_and_provider_writes(db_session, owned, local_boundaries):
    principal, project, reservation, job, _ = owned
    active = authority.current_execution.get()
    metadata = VideoMetadata(platform="youtube", slot="content_1", url="https://youtu.be/fixture", views=30)
    item = storage.upsert_video_metadata(project, metadata)["id"]
    stale = replace(active, generation=active.generation - 1)
    with authority.execution_scope(stale):
        for write in (
            lambda: job_runtime.transition_job(job.id, Status.EXTRACTING_TRANSCRIPT),
            lambda: storage.upsert_video_metadata(project, metadata.model_copy(update={"views": 99})),
            lambda: storage.replace_transcript_segments(project, "youtube", item, [], slot="content_1"),
            lambda: storage.update_content_cache_identity(item, content_hash="x", metadata_hash="x", transcript_hash="x"),
            lambda: storage.update_project_status(project, "failed"),
            lambda: storage.replace_rag_chunks(project, []),
            lambda: admit(db_session, owned),
        ):
            with pytest.raises(authority.ExecutionRejected) as outcome:
                write()
            assert outcome.value.failure.code == "STALE_EXECUTION"
    assert storage.get_video_by_project_slot(project, "content_1")["views"] == 30
    assert job.status == "EXTRACTING_METADATA" and reservation.state == "processing"
    assert db_session.get(BudgetAccount, principal.user_id).reserved_usd == 0


@pytest.mark.parametrize("dispatched", [False, True])
def test_invalidation_preserves_exposure_and_late_financial_evidence(db_session, owned, local_boundaries, dispatched):
    principal, project, reservation, job, _ = owned
    active = authority.current_execution.get()
    identifier = admit(db_session, owned)
    if dispatched:
        accounting.claim(db_session, identifier, principal)
    assert authority.invalidate_execution(db_session, active)
    assert not authority.invalidate_execution(db_session, active)
    with pytest.raises(authority.ExecutionRejected):
        admit(db_session, owned, slot="content_2")
    if dispatched:
        assert accounting.finish(db_session, identifier, "completed", response_status=200)
    else:
        with pytest.raises(authority.ExecutionRejected):
            accounting.claim(db_session, identifier, principal)
    operation = db_session.get(ProviderOperation, identifier)
    assert operation.state == ("completed" if dispatched else "admitted")
    assert db_session.get(BudgetAccount, principal.user_id).reserved_usd > 0
    assert reservation.state == "processing" and job.status == "FAILED"
    assert storage.get_project_record(project)["status"] == "created"


def test_sql_index_publication_requires_current_generation(db_session, owned, local_boundaries):
    _, project, reservation, job, _ = owned
    move_to_index(db_session, job, reservation)
    current = authority.claim_phase(db_session, job, reservation, "index", owned[-1], f"index:{job.id}")
    slots = ("content_1", "content_2")
    chunks = [owned_chunk(current, slot) for slot in slots]
    records = [chunk.model_dump() for chunk in chunks]
    _assert_publication_identifiers(records)
    assert [owned_chunk(current, slot) for slot in slots] == chunks
    stale = replace(current, generation=current.generation - 1)
    stale_chunks = [owned_chunk(stale, slot) for slot in slots]
    assert [chunk.chunk_id for chunk in stale_chunks] == [chunk.chunk_id for chunk in chunks]
    assert {chunk.qdrant_point_id for chunk in stale_chunks}.isdisjoint(chunk.qdrant_point_id for chunk in chunks)
    with authority.execution_scope(current):
        assert storage.publish_rag_index(project, chunks, [])
        digest = job.index_publication_digest
        assert digest and storage.get_rag_chunks(project) == records
        unverified = chunks[0].model_copy(update={"qdrant_point_id": None})
        with pytest.raises(authority.ExecutionRejected) as incomplete:
            storage.publish_rag_index(project, [unverified, chunks[1]], records)
        assert incomplete.value.failure.code == "EXECUTION_PUBLICATION_MISMATCH"
        assert storage.get_rag_chunks(project) == records and job.index_publication_digest == digest
    with authority.execution_scope(stale), pytest.raises(authority.ExecutionRejected) as rejected:
        storage.publish_rag_index(project, stale_chunks, records)
    assert rejected.value.failure.code == "STALE_EXECUTION"
    assert storage.get_rag_chunks(project) == records and job.index_publication_digest == digest


def test_index_lease_is_rechecked_after_project_lock(db_session, owned, local_boundaries, monkeypatch):
    _, project, reservation, job, _ = owned
    move_to_index(db_session, job, reservation)
    claim = authority.claim_phase(db_session, job, reservation, "index", owned[-1], f"index:{job.id}")
    chunk = owned_chunk(claim)
    expired = authority._utc(job.lease_expires_at)
    readings = iter((expired - timedelta(microseconds=1), expired))
    monkeypatch.setattr(authority, "database_now", lambda _: next(readings))
    with authority.execution_scope(claim), pytest.raises(authority.ExecutionRejected) as rejected:
        storage.publish_rag_index(project, [chunk], [])
    assert rejected.value.failure.code == "EXECUTION_EXPIRED"
    assert storage.get_rag_chunks(project) == []


def test_late_vector_upsert_cannot_overwrite_newer_publication(offline_vector_index):
    from app.rag import indexing_service
    from app.services import qdrant_service

    state = offline_vector_index
    assert indexing_service.index_project(state.project_id).status == "indexed"
    legacy = state.sql[:]
    current = authority.ExecutionClaim("fixture-job", state.project_id, "fixture-r", "owner", "index", 3)
    stale = replace(current, generation=current.generation - 1)

    def publication(execution):
        chunks = [OwnedIndexChunk(**record, publication_id=execution.publication_id) for record in legacy]
        ids = manifest_point_ids([point_payload(chunk) for chunk in chunks], state.snapshot)
        for chunk in chunks:
            chunk.qdrant_point_id = ids[chunk.chunk_id]
        return chunks

    current_chunks = publication(current)
    stale_chunks = publication(stale)
    assert publication(current) == current_chunks
    assert {chunk.qdrant_point_id for chunk in current_chunks}.isdisjoint(chunk.qdrant_point_id for chunk in stale_chunks)
    qdrant_service.upsert_chunk_vectors(current_chunks, [[0.6, 0.8]] * len(current_chunks))
    state.sql[:] = [chunk.model_dump() for chunk in current_chunks]
    before = qdrant_service.read_compatible_vectors(state.sql, state.compatibility)
    qdrant_service.upsert_chunk_vectors(stale_chunks, [[0.8, 0.6]] * len(stale_chunks))
    assert qdrant_service.read_compatible_vectors(state.sql, state.compatibility) == before
    assert list(before)
    assert set(before) == set(published_point_ids(state.project_id, state.sql, state.snapshot, state.compatibility))


def test_index_service_stages_owned_publication_and_preserves_legacy_links(offline_vector_index, monkeypatch):
    from app.rag import indexing_service

    state = offline_vector_index
    assert indexing_service.index_project(state.project_id).status == "indexed"
    legacy_ids = set(published_point_ids(state.project_id, state.sql, state.snapshot, state.compatibility))
    assert legacy_ids
    checks = []
    # This service test supplies a fake execution database. SQL fencing is exercised separately.
    monkeypatch.setattr(indexing_service, "checkpoint", lambda project, boundary, phase: checks.append(boundary))
    monkeypatch.setattr(storage, "verify_index_extraction", lambda project: checks.append("index_snapshot"))
    claim = authority.ExecutionClaim("fixture-job", state.project_id, "fixture-r", "owner", "index", 2)
    with authority.execution_scope(claim):
        assert indexing_service.index_project(state.project_id).status == "indexed"
    _assert_publication_identifiers(state.sql)
    assert {row["publication_id"] for row in state.sql} == {claim.publication_id}
    ids = set(published_point_ids(state.project_id, state.sql, state.snapshot, state.compatibility))
    assert ids and ids.isdisjoint(legacy_ids)
    assert state.client.retrieve(indexing_service.get_settings().qdrant_collection, list(legacy_ids))
    assert "vector_upsert" in checks

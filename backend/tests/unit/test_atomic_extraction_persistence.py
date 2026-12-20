"""Fault injection for the owned source, handoff and completion transactions."""

from dataclasses import replace

import httpx
import pytest
from celery.exceptions import Reject
from sqlalchemy import event, select

from app.core.failures import OperationFailure
from app.db.models.account import DispatchOutbox, ProviderOperation, UserEntitlement
from app.db.models.evidence_chunk import EvidenceChunk
from app.db.models.extraction_receipt import ExtractionReceipt
from app.db.models.metadata_snapshot import MetadataSnapshot
from app.db.models.project import Project
from app.db.models.transcript_segment import TranscriptSegment as StoredSegment
from app.db.repositories import storage_repository as storage
from app.db.repositories.content_item_repository import ContentItemRepository
from app.db.repositories.job_repository import JobRepository
from app.db.repositories.metadata_repository import MetadataRepository
from app.db.repositories.transcript_repository import TranscriptRepository
from app.extraction import bounded_provider
from app.models.video import TranscriptSegment, VideoExtractionResult, VideoMetadata
from app.schemas.ingestion import IngestionJobStatus as Status
from app.services import execution_authority as authority, project_service
from app.services.evidence_quality import validate_extraction
from app.workers import ingestion_tasks, job_runtime, owned_execution
from tests.extraction_receipt_fixtures import owned_chunk, persist_slot
from tests.unit.test_bounded_extraction import fake_transport, metadata, owned, unclaimed  # noqa: F401
from tests.unit.test_execution_authority import local_boundaries, move_to_index  # noqa: F401


class InjectedFailure(RuntimeError):
    pass


def fail():
    raise InjectedFailure("synthetic-private-diagnostic")


@pytest.mark.parametrize("boundary,stage", [
    ("after_metadata", "transcript_persistence"),
    ("transcript", "transcript_persistence"),
    ("flags", "evidence_flags"),
    ("cache_identity", "cache_identity_persistence"),
    ("receipt", "receipt_persistence"),
    ("commit", "source_commit"),
])
def test_source_transaction_rollback_preserves_previous_snapshot(
    db_session, owned, local_boundaries, monkeypatch, caplog, boundary, stage,
):
    _, project, reservation, job, _ = owned
    previous = validate_extraction(VideoExtractionResult(
        metadata=VideoMetadata(
            platform="youtube", slot="content_1", url=metadata()["url"], title="Prior evidence",
            views=20, extraction_status="partial",
        ),
        transcript_segments=[TranscriptSegment(
            segment_index=0, start_time=0, end_time=4, text="Previously stored evidence.",
        )],
    ))
    old = storage.upsert_video_metadata(project, previous.metadata)
    storage.replace_transcript_segments(project, "youtube", old["id"], previous.transcript_segments, slot="content_1")
    content_hash, metadata_hash, transcript_hash = project_service._cache_hashes(previous)
    storage.update_content_cache_identity(
        old["id"], content_hash=content_hash, metadata_hash=metadata_hash, transcript_hash=transcript_hash,
    )
    before = storage.get_video_by_project_slot(project, "content_1")
    segments_before = storage.get_transcript_segments(project, "youtube", "content_1")

    def fail_after_write(cls, name):
        original = getattr(cls, name)

        def write(*args, **kwargs):
            original(*args, **kwargs)
            fail()

        monkeypatch.setattr(cls, name, write)

    def after_receipt_flush(session, _):
        if session.connection().execute(select(ExtractionReceipt.job_id)).scalar():
            fail()

    def before_commit(session):
        if session.get(ExtractionReceipt, (job.id, "content_1")) is not None:
            fail()

    if boundary == "after_metadata":
        def reject_transcript(*args, **kwargs):
            assert db_session.scalar(select(MetadataSnapshot.id).where(
                MetadataSnapshot.title == "Replacement evidence",
            ))
            fail()

        monkeypatch.setattr(TranscriptRepository, "replace", reject_transcript)
    elif boundary == "transcript":
        fail_after_write(TranscriptRepository, "replace")
    elif boundary == "flags":
        fail_after_write(ContentItemRepository, "update_transcript_state")
    elif boundary == "cache_identity":
        fail_after_write(ContentItemRepository, "set_cache_identity")
    elif boundary == "receipt":
        event.listen(db_session, "after_flush_postexec", after_receipt_flush)
    else:
        event.listen(db_session, "before_commit", before_commit)

    try:
        with pytest.raises(OperationFailure) as failure:
            persist_slot(project, captions=True, title="Replacement evidence")
    finally:
        if boundary == "receipt":
            event.remove(db_session, "after_flush_postexec", after_receipt_flush)
        elif boundary == "commit":
            event.remove(db_session, "before_commit", before_commit)

    assert failure.value.failure.code == "EXTRACTION_PERSISTENCE_FAILED"
    assert failure.value.failure.stage == stage and isinstance(failure.value.__cause__, InjectedFailure)
    diagnostic = next(record for record in caplog.records if record.msg == "extraction.source_transaction_failed")
    assert diagnostic.failure.stage == stage and diagnostic.diagnostic_fields["reservation_id"] == reservation.id
    assert "synthetic-private-diagnostic" not in caplog.text
    assert storage.get_video_by_project_slot(project, "content_1") == before
    assert len(db_session.scalars(select(MetadataSnapshot)).all()) == 1
    assert storage.get_transcript_segments(project, "youtube", "content_1") == segments_before
    assert db_session.get(ExtractionReceipt, (job.id, "content_1")) is None
    with pytest.raises(OperationFailure) as handoff:
        owned_execution.queue_index(reservation.id, job.id)
    assert handoff.value.failure.code == "EXTRACTION_RECEIPT_MISSING"


def test_inconsistent_snapshot_flags_cannot_create_receipt(db_session, owned, local_boundaries, monkeypatch):
    _, project, _, job, _ = owned
    write = MetadataRepository.create_snapshot

    def mismatched_snapshot(repo, **kwargs):
        snapshot = write(repo, **kwargs)
        snapshot.raw_payload = {**snapshot.raw_payload, "transcript_available": False}
        return snapshot

    monkeypatch.setattr(MetadataRepository, "create_snapshot", mismatched_snapshot)
    with pytest.raises(OperationFailure) as failure:
        persist_slot(project, captions=True)
    assert failure.value.failure.stage == "receipt_persistence"
    assert storage.get_video_by_project_slot(project, "content_1") is None
    assert db_session.get(ExtractionReceipt, (job.id, "content_1")) is None


@pytest.mark.parametrize("boundary", ["transition", "outbox", "lease", "commit"])
def test_handoff_rollback_leaves_live_extraction_and_no_outbox(
    db_session, owned, local_boundaries, monkeypatch, boundary,
):
    _, project, reservation, job, _ = owned
    persist_slot(project, "content_1")
    persist_slot(project, "content_2")
    lease = job.lease_expires_at
    identifier = f"index:{job.id}"
    dispatched = []
    monkeypatch.setattr("app.workers.dispatch_outbox.dispatch", lambda **kwargs: dispatched.append(kwargs))

    def fail_after_transition(repo, job_id, target):
        result = original_transition(repo, job_id, target)
        if target == Status.CHUNKING:
            fail()
        return result

    def fail_after_outbox_flush(session, _):
        if session.connection().execute(select(DispatchOutbox.id).where(DispatchOutbox.id == identifier)).scalar():
            fail()

    def fail_on_lease_write(_, value, previous, __):
        if value is None and previous == lease:
            fail()

    def fail_on_commit(session):
        if job.status == Status.CHUNKING:
            assert job.lease_expires_at is None
            fail()

    original_transition = JobRepository.transition
    if boundary == "transition":
        monkeypatch.setattr(JobRepository, "transition", fail_after_transition)
    elif boundary == "outbox":
        event.listen(db_session, "after_flush_postexec", fail_after_outbox_flush)
    elif boundary == "lease":
        event.listen(type(job).lease_expires_at, "set", fail_on_lease_write)
    else:
        event.listen(db_session, "before_commit", fail_on_commit)
    try:
        with pytest.raises(OperationFailure) as failure:
            owned_execution.queue_index(reservation.id, job.id)
    finally:
        if boundary == "outbox":
            event.remove(db_session, "after_flush_postexec", fail_after_outbox_flush)
        elif boundary == "lease":
            event.remove(type(job).lease_expires_at, "set", fail_on_lease_write)
        elif boundary == "commit":
            event.remove(db_session, "before_commit", fail_on_commit)

    assert failure.value.failure.code == "INDEX_HANDOFF_PERSISTENCE_FAILED"
    assert isinstance(failure.value.__cause__, InjectedFailure)
    assert job.status == Status.EXTRACTING_METADATA and job.lease_expires_at == lease
    assert db_session.get(DispatchOutbox, identifier) is None and dispatched == []
    assert len(db_session.scalars(select(ExtractionReceipt)).all()) == 2
    with pytest.raises(Reject):
        owned_execution.owned_task("index")(lambda _: pytest.fail("Incomplete handoff executed"))(job.id)


def test_broker_failure_leaves_one_committed_handoff(db_session, owned, local_boundaries, monkeypatch):
    _, project, reservation, job, _ = owned
    persist_slot(project, "content_1")
    persist_slot(project, "content_2")
    calls = []

    def broker(*, only_id):
        row = db_session.get(DispatchOutbox, only_id)
        assert job.status == Status.CHUNKING and job.lease_expires_at is None
        assert (row.id, row.task_name, row.argument, row.reservation_id, row.state) == (
            f"index:{job.id}", "creatorlens.index_project", job.id, reservation.id, "pending",
        )
        calls.append(only_id)
        fail()

    monkeypatch.setattr("app.workers.dispatch_outbox.dispatch", broker)
    with pytest.raises(InjectedFailure):
        owned_execution.queue_index(reservation.id, job.id)
    with pytest.raises(authority.ExecutionRejected):
        owned_execution.queue_index(reservation.id, job.id)
    assert calls == [f"index:{job.id}"]
    assert reservation.state == "processing" and job.execution_generation == 1
    assert db_session.get(DispatchOutbox, calls[0]).state == "pending"


@pytest.mark.parametrize("defect,code", [
    ("missing", "EXTRACTION_RECEIPT_MISSING"),
    ("foreign_job", "EXTRACTION_RECEIPT_MISSING"),
    ("source", "EXTRACTION_RECEIPT_SOURCE_MISMATCH"),
    ("revision", "EXTRACTION_RECEIPT_REVISION_MISMATCH"),
    ("generation", "EXTRACTION_RECEIPT_EXECUTION_MISMATCH"),
    ("reservation", "EXTRACTION_RECEIPT_EXECUTION_MISMATCH"),
    ("ineligible", "EXTRACTION_RECEIPT_INELIGIBLE"),
])
def test_handoff_rejects_unaccepted_current_job_evidence(
    db_session, owned, local_boundaries, defect, code,
):
    _, project, reservation, job, _ = owned
    persist_slot(project, "content_1", captions=True)
    if defect == "missing":
        storage.upsert_video_metadata(project, VideoMetadata(
            platform="youtube", slot="content_2", url="https://youtu.be/old_fixture", views=1000,
        ))
    else:
        persist_slot(project, "content_2", views=None if defect == "ineligible" else 12)
        receipt = db_session.get(ExtractionReceipt, (job.id, "content_2"))
        if defect == "foreign_job":
            from app.db.models.ingestion_job import IngestionJob
            other = IngestionJob(id="completed-old-job", project_id=project, status="READY",
                                 created_at=job.created_at, updated_at=job.updated_at)
            db_session.add(other)
            db_session.flush()
            receipt.job_id = other.id
        elif defect == "source":
            db_session.get(Project, project).content_2_url = "https://youtu.be/other_source"
        elif defect == "revision":
            db_session.get(MetadataSnapshot, receipt.snapshot_id).title = "Substituted after acceptance"
        elif defect == "generation":
            receipt.execution_generation += 1
        elif defect == "reservation":
            from app.services.account_usage import reserve
            from tests.unit.test_account_entitlements import account, project as create_project

            another_owner = account(db_session)
            another_reservation, _ = reserve(
                db_session, another_owner, create_project(db_session, another_owner), "another-receipt-owner",
            )
            receipt.reservation_id = another_reservation.id
    db_session.flush()
    with pytest.raises(OperationFailure) as failure:
        owned_execution.queue_index(reservation.id, job.id)
    assert failure.value.failure.code == code
    assert job.lease_expires_at is not None and job.status == Status.EXTRACTING_METADATA
    assert db_session.get(DispatchOutbox, f"index:{job.id}") is None


@pytest.mark.parametrize("loss", ["invalidated", "stale", "expired_after_lock"])
def test_source_and_receipt_cannot_commit_after_authority_loss(
    db_session, owned, local_boundaries, monkeypatch, loss,
):
    _, project, _, job, _ = owned
    claim = authority.current_execution.get()
    if loss == "invalidated":
        assert authority.invalidate_execution(db_session, claim)
    elif loss == "stale":
        claim = replace(claim, generation=claim.generation - 1)
    else:
        original = storage.lock_execution_project

        def lock(session, execution, boundary):
            project_row = original(session, execution, boundary)
            expired = authority._utc(job.lease_expires_at)
            monkeypatch.setattr(authority, "database_now", lambda _: expired)
            return project_row

        monkeypatch.setattr(storage, "lock_execution_project", lock)
    with authority.execution_scope(claim), pytest.raises(authority.ExecutionRejected):
        persist_slot(project, captions=True)
    assert storage.get_video_by_project_slot(project, "content_1") is None
    assert db_session.scalars(select(ExtractionReceipt)).all() == []


def test_index_requires_receipts_after_handoff_and_before_publication(
    db_session, owned, local_boundaries,
):
    _, project, reservation, job, config = owned
    outbox = move_to_index(db_session, job, reservation)
    receipt = db_session.get(ExtractionReceipt, (job.id, "content_2"))
    snapshot = db_session.get(MetadataSnapshot, receipt.snapshot_id)
    title = snapshot.title
    snapshot.title = "Changed after handoff"
    with pytest.raises(authority.ExecutionRejected) as failure:
        authority.claim_phase(db_session, job, reservation, "index", config, outbox.id)
    assert failure.value.failure.code == "EXTRACTION_RECEIPT_REVISION_MISMATCH"
    assert outbox.state == "pending" and job.status == Status.CHUNKING and job.execution_generation == 1

    snapshot.title = title
    db_session.flush()
    claim = authority.claim_phase(db_session, job, reservation, "index", config, outbox.id)
    snapshot.title = "Changed after claim"
    db_session.flush()
    with authority.execution_scope(claim):
        with pytest.raises(authority.ExecutionRejected):
            storage.verify_index_extraction(project)
        with pytest.raises(authority.ExecutionRejected):
            storage.publish_rag_index(project, [owned_chunk(claim)], [])
    assert not storage.get_rag_chunks(project) and job.index_publication_digest is None


def test_completion_requires_current_verified_index_and_consumes_once(db_session, owned, local_boundaries):
    principal, project, reservation, job, config = owned
    outbox = move_to_index(db_session, job, reservation)
    claim = authority.claim_phase(db_session, job, reservation, "index", config, outbox.id)
    with authority.execution_scope(claim):
        job_runtime.transition_job(job.id, Status.INDEXING)
        with pytest.raises(authority.ExecutionRejected):
            job_runtime.complete_indexed_job(job.id, project, Status.PARTIAL_READY)
        assert (reservation.state, job.status) == ("processing", Status.INDEXING)
        chunk = owned_chunk(claim)
        assert storage.publish_rag_index(project, [chunk], [])
        with pytest.raises(authority.ExecutionRejected):
            job_runtime.complete_indexed_job(job.id, project, Status.READY)
        stored_chunk = db_session.get(EvidenceChunk, chunk.chunk_id)
        stored_chunk.qdrant_point_id = "different-point"
        db_session.flush()
        with pytest.raises(authority.ExecutionRejected):
            job_runtime.complete_indexed_job(job.id, project, Status.PARTIAL_READY)
        stored_chunk.qdrant_point_id = chunk.qdrant_point_id
        db_session.flush()
        job_runtime.complete_indexed_job(job.id, project, Status.PARTIAL_READY)
        job_runtime.complete_indexed_job(job.id, project, Status.PARTIAL_READY)
    entitlement = db_session.get(UserEntitlement, principal.user_id)
    assert job.status == Status.PARTIAL_READY and reservation.state == "completed"
    assert (entitlement.reserved, entitlement.consumed) == (0, 1)


def test_provider_success_then_local_failure_stops_before_second_slot(
    db_session, owned, local_boundaries, monkeypatch,
):
    principal, project, reservation, job, config = owned
    calls = []

    def respond(request):
        calls.append(request.url.params["url"])
        if request.url.path.endswith("metadata"):
            return httpx.Response(200, json=metadata())
        return httpx.Response(200, json={"lang": "en", "content": []})

    fake_transport(monkeypatch, respond)
    monkeypatch.setattr(project_service, "get_settings", lambda: config)
    for field in ("get_project_record", "update_project_status", "get_cached_extraction"):
        monkeypatch.setattr(project_service, field, getattr(storage, field))
    original = TranscriptRepository.replace

    def failed_write(*args, **kwargs):
        original(*args, **kwargs)
        fail()

    monkeypatch.setattr(TranscriptRepository, "replace", failed_write)
    with pytest.raises(job_runtime.WorkerTaskFailedError, match="could not be saved"):
        ingestion_tasks.ingest_project_task.run.__wrapped__(ingestion_tasks.ingest_project_task, job.id)
    assert calls == [metadata()["url"]] * 2
    operations = db_session.scalars(select(ProviderOperation).where(ProviderOperation.project_id == project)).all()
    assert len(operations) == 2 and {row.state for row in operations} == {"completed"}
    assert job.status == Status.FAILED and job.error_code == "EXTRACTION_PERSISTENCE_FAILED"
    assert reservation.state == "needs_reconciliation"
    entitlement = db_session.get(UserEntitlement, principal.user_id)
    assert (entitlement.reserved, entitlement.consumed) == (1, 0)
    assert db_session.scalars(select(ExtractionReceipt)).all() == []
    assert db_session.get(DispatchOutbox, f"index:{job.id}") is None
    stored = storage.get_video_by_project_slot(project, "content_1")
    assert stored["views"] == 1234 and not stored["transcript_available"]
    from app.extraction.cache import plan
    assert plan(db_session, metadata()["url"], "youtube", config).metadata.views == 1234


@pytest.mark.parametrize("status,payload,code", [
    (401, None, "PROVIDER_ACCESS_DENIED"),
    (429, None, "PROVIDER_QUOTA_REJECTED"),
    (200, {"content": {"malformed": True}}, "PROVIDER_RESPONSE_INVALID"),
])
def test_native_provider_failure_is_not_missing_captions(db_session, owned, monkeypatch, status, payload, code):
    def respond(request):
        if request.url.path.endswith("metadata"):
            return httpx.Response(200, json=metadata())
        return httpx.Response(status, json=payload)

    fake_transport(monkeypatch, respond)
    if status == 200:
        with pytest.raises(bounded_provider.ExtractionSafetyError) as failure:
            bounded_provider.extract(owned[1], "content_1", "youtube", metadata()["url"])
        assert failure.value.failure.code == code
    else:
        result = bounded_provider.extract(owned[1], "content_1", "youtube", metadata()["url"])
        assert result.metadata.extraction_status == "partial" and not result.transcript_segments
        assert result.metadata.views == 1234
        provenance = result.metadata.transcript_evidence["provenance"]
        assert provenance["acquisition_status"] == "provider_rejected"
        assert provenance["provider_error_code"] == code and provenance["provider_status"] == status
    operations = db_session.scalars(select(ProviderOperation)).all()
    assert len(operations) == 2
    assert {operation.state for operation in operations} == {
        "completed", "unavailable" if status != 200 else "needs_reconciliation",
    }
    assert db_session.scalars(select(ExtractionReceipt)).all() == []


@pytest.mark.parametrize("change", ["none", "tampered_segments", "different_source", "different_owner"])
def test_stored_cache_compatibility_and_receipt(db_session, owned, local_boundaries, monkeypatch, change):
    from app.core.access import current_principal
    from app.extraction.policy import POLICY_VERSION
    from tests.unit.test_account_entitlements import account

    principal, project, reservation, job, config = owned
    url = metadata()["url"]
    result = validate_extraction(VideoExtractionResult(
        metadata=VideoMetadata(
            platform="youtube", slot="content_1", url=url, views=500, duration_seconds=30,
            extraction_status="partial", transcript_source="supadata_platform_captions",
            transcript_evidence={"provenance": {"extraction_policy": POLICY_VERSION}},
        ),
        transcript_segments=[TranscriptSegment(
            segment_index=0, start_time=0, end_time=6, text="The cached source contains a specific explanation.",
        )],
    ))
    content_hash, metadata_hash, transcript_hash = project_service._cache_hashes(result)
    owner = account(db_session) if change == "different_owner" else principal
    token = current_principal.set(owner)
    try:
        with authority.execution_scope(None):
            storage.create_project_record("stored-cache-project", "ready", content_1_url=url, content_2_url="unused")
            if change == "different_source":
                result.metadata.url = "https://youtu.be/wrong_source"
            old = storage.upsert_video_metadata("stored-cache-project", result.metadata, normalized_url=url)
            storage.replace_transcript_segments("stored-cache-project", "youtube", old["id"], result.transcript_segments, slot="content_1")
            storage.update_content_cache_identity(
                old["id"], content_hash=content_hash, metadata_hash=metadata_hash, transcript_hash=transcript_hash,
            )
    finally:
        current_principal.reset(token)
    if change == "tampered_segments":
        db_session.scalar(select(StoredSegment)).text = "Inconsistent cached caption."
    db_session.flush()
    monkeypatch.setattr(config, "evidence_cache_max_age_seconds", 86400, raising=False)
    monkeypatch.setattr(project_service, "get_settings", lambda: config)
    monkeypatch.setattr(project_service, "get_cached_extraction", storage.get_cached_extraction)
    monkeypatch.setattr(project_service, "update_content_cache_observation", lambda *_, **__: fail())
    calls = []

    def fresh_source(**kwargs):
        calls.append(kwargs["url"])
        return result.model_copy(deep=True, update={"metadata": result.metadata.model_copy(update={"url": url})})

    monkeypatch.setattr(project_service, "_extract_url", fresh_source)
    assert project_service._extract_and_store_platform(project, "content_1", "youtube", url) == "partial"
    assert calls == ([] if change == "none" else [url])
    receipt = db_session.get(ExtractionReceipt, (job.id, "content_1"))
    assert receipt.reused_cache == (change == "none") and receipt.reservation_id == reservation.id
    assert storage.get_video_by_project_slot(project, "content_1")["id"] != old["id"]
    if change == "none":
        from app.services import execution_recovery

        monkeypatch.setattr(execution_recovery, "database_session", storage.database_session)
        fingerprint = receipt.source_fingerprint
        persist_slot(project, "content_2")
        owned_execution.queue_index(reservation.id, job.id)
        identifier = f"index:{job.id}"
        first = authority.claim_phase(db_session, job, reservation, "index", config, identifier)
        job.lease_expires_at = authority.database_now(db_session)
        db_session.flush()
        assert execution_recovery.recover_job(job.id, settings=config).action == "index_requeued"
        recovered = authority.claim_phase(db_session, job, reservation, "index", config, identifier)
        assert recovered.generation == first.generation + 1 and recovered.extraction_generation == receipt.execution_generation
        assert receipt.reused_cache and receipt.source_fingerprint == fingerprint and calls == []

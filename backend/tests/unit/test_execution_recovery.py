"""Deterministic dispatch and execution recovery using the existing offline fixtures."""

from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from kombu.exceptions import EncodeError
from app.core.failures import Failure, OperationFailure

from app.db.models.account import DispatchOutbox, UserEntitlement
from app.db.models.extraction_receipt import ExtractionReceipt
from app.db.models.metadata_snapshot import MetadataSnapshot
from app.db.repositories import storage_repository as storage
from app.extraction import accounting
from app.schemas.ingestion import IngestionJobStatus as Status
from app.services import execution_authority as authority, execution_recovery as recovery
from app.workers import dispatch_outbox as relay, job_runtime, owned_execution
from app.workers.celery_app import celery_app
from tests.extraction_receipt_fixtures import owned_chunk
from tests.unit.test_bounded_extraction import admit, owned, unclaimed  # noqa: F401
from tests.unit.test_execution_authority import local_boundaries, move_to_index  # noqa: F401


publish_due = relay.dispatch


@pytest.fixture
def recovery_clock(db_session, monkeypatch, local_boundaries):
    clock = SimpleNamespace(now=authority.database_now(db_session), transactions=0)

    @contextmanager
    def database():
        clock.transactions += 1
        try:
            with db_session.begin_nested():
                yield db_session
        finally:
            clock.transactions -= 1

    for module in (recovery, relay):
        monkeypatch.setattr(module, "database_session", database)
    for module in (authority, relay, recovery, job_runtime):
        monkeypatch.setattr(module, "database_now", lambda _: clock.now)
    return clock


def test_broker_acknowledgement_and_worker_claim_overlap(db_session, unclaimed, recovery_clock, monkeypatch):
    _, _, reservation, job, settings = unclaimed
    monkeypatch.setattr(owned_execution, "get_settings", lambda: settings)
    calls = []

    @owned_execution.owned_task("extraction")
    def worker(_):
        calls.append(authority.current_execution.get())
        return "authorized"

    def broker(task, *, args, task_id, retry):
        assert recovery_clock.transactions == 0 and task_id == job.id and retry is False
        assert worker(*args) == "authorized"
        raise ConnectionError("acknowledgement lost")

    monkeypatch.setattr(celery_app, "send_task", broker)
    assert publish_due(only_id=job.id) == 0
    outbox = db_session.get(DispatchOutbox, job.id)
    assert (outbox.state, outbox.attempts, outbox.next_attempt_at) == ("claimed", 1, None)
    assert worker(job.id) == {"status": "deduplicated"}
    assert len(calls) == 1 and reservation.state == "processing"


@pytest.mark.parametrize("interruption", ["dispatcher_gone", "result_write_failed"])
def test_abandoned_publication_has_bounded_recovery(
    db_session, unclaimed, recovery_clock, monkeypatch, interruption,
):
    _, _, reservation, job, settings = unclaimed
    outbox = db_session.get(DispatchOutbox, job.id)
    calls = []

    def broker(task, **kwargs):
        assert recovery_clock.transactions == 0
        calls.append(kwargs["task_id"])

    monkeypatch.setattr(celery_app, "send_task", broker)
    if interruption == "dispatcher_gone":
        old = relay._reserve_attempt(job.id, settings)
        assert old and old.number == 1
    else:
        original = relay._record_attempt

        def fail_result(attempt, *args):
            with db_session.begin_nested():
                original(attempt, *args)
                db_session.flush()
                raise RuntimeError("result write rolled back")

        with monkeypatch.context() as patch:
            patch.setattr(relay, "_record_attempt", fail_result)
            assert publish_due(only_id=job.id) == 1
        assert len(calls) == 1
    assert (outbox.state, outbox.attempts) == ("publishing", 1)
    assert publish_due(only_id=job.id) == 0
    recovery_clock.now = authority._utc(outbox.next_attempt_at)
    assert publish_due(only_id=job.id) == 1
    assert (outbox.state, outbox.attempts, reservation.state) == ("sent", 2, "reserved")
    if interruption == "dispatcher_gone":
        relay._record_attempt(old, "uncertain", settings)
        assert (outbox.state, outbox.attempts) == ("sent", 2)
    assert set(calls) == {job.id}


@pytest.mark.parametrize("outcome", ["known_unsent", "unknown", "sent", "queue", "overall", "invalidated", "invalid_identity"])
def test_dispatch_terminal_dispositions(db_session, unclaimed, recovery_clock, monkeypatch, outcome):
    principal, project, reservation, job, settings = unclaimed
    settings.outbox_max_attempts = 1
    monkeypatch.setattr(relay, "get_settings", lambda: settings)
    outbox = db_session.get(DispatchOutbox, job.id)
    calls = []

    def broker(*_, **__):
        calls.append(1)
        if outcome == "known_unsent":
            raise EncodeError("not serialized")
        if outcome == "unknown":
            raise ConnectionError("acknowledgement lost")

    monkeypatch.setattr(celery_app, "send_task", broker)
    if outcome == "invalid_identity":
        outbox.task_name = "creatorlens.index_project"
        db_session.flush()
        assert publish_due(only_id=job.id) == 0
        assert (outbox.state, job.status, job.error_code, reservation.state) == (
            "closed", "FAILED", "DISPATCH_IDENTITY_INVALID", "reserved",
        )
        return
    if outcome == "queue":
        recovery_clock.now = authority._utc(job.lease_expires_at)
    elif outcome == "overall":
        job.lease_expires_at = job.execution_deadline_at
        recovery_clock.now = authority._utc(job.execution_deadline_at)
    elif outcome == "invalidated":
        claim = authority.ExecutionClaim(job.id, project, reservation.id, principal.user_id, "extraction", 0)
        assert authority.invalidate_execution(db_session, claim)
    count = publish_due(only_id=job.id)
    assert count == (1 if outcome == "sent" else 0)
    if outcome in {"unknown", "sent"}:
        assert job.status == "PENDING"
        recovery_clock.now = authority._utc(outbox.next_attempt_at)
        assert publish_due(only_id=job.id) == 0
    code = {"queue": "QUEUE_EXPIRED", "overall": "EXECUTION_EXPIRED", "sent": "QUEUE_EXPIRED",
            "invalidated": "STALE_EXECUTION"}.get(outcome, "DISPATCH_ATTEMPTS_EXHAUSTED")
    assert job.status == "FAILED" and job.error_code == code
    assert outbox.state == ("exhausted" if code == "DISPATCH_ATTEMPTS_EXHAUSTED" else "closed")
    assert publish_due(only_id=job.id) == 0
    assert len(calls) == (1 if outcome in {"known_unsent", "unknown", "sent"} else 0)
    assert reservation.state == "reserved" and db_session.get(UserEntitlement, principal.user_id).reserved == 1


def test_invalid_dispatch_cannot_mutate_a_different_reservation(db_session, unclaimed, recovery_clock, monkeypatch):
    from app.db.repositories.job_repository import JobRepository
    from app.services.account_usage import reserve
    from tests.unit.test_account_entitlements import account, project as create_project

    _, _, reservation, job, _ = unclaimed
    other_owner = account(db_session)
    other_project = create_project(db_session, other_owner)
    other, _ = reserve(db_session, other_owner, other_project, "unrelated-dispatch-reservation")
    other_job = JobRepository(db_session).create(other_project)
    other.job_id = other_job.id
    outbox = db_session.get(DispatchOutbox, job.id)
    outbox.reservation_id = other.id
    db_session.flush()
    monkeypatch.setattr(celery_app, "send_task", lambda *args, **kwargs: pytest.fail("Wrong reservation was dispatched."))
    assert publish_due(only_id=job.id) == 0 and outbox.state == "closed"
    assert (job.status, reservation.state, other_job.status, other.state) == ("PENDING", "reserved", "PENDING", "reserved")
    recovery_clock.now = authority._utc(job.lease_expires_at)
    assert recovery.recover_job(job.id).reconciliation_required
    assert (job.status, reservation.state, other_job.status, other.state) == ("FAILED", "reserved", "PENDING", "reserved")


@pytest.mark.parametrize("provider_state", [None, "admitted", "completed", "running"])
def test_expired_extraction_is_closed_without_replay(
    db_session, owned, recovery_clock, provider_state,
):
    principal, _, reservation, job, _ = owned
    if provider_state is not None:
        operation = admit(db_session, owned)
        if provider_state != "admitted":
            accounting.claim(db_session, operation, principal)
        if provider_state == "completed":
            accounting.finish(db_session, operation, "completed", response_status=200, verified_duration=30)
    recovery_clock.now = authority._utc(job.lease_expires_at)
    result, = recovery.recover_executions(limit=1)
    assert (result.action, result.reason, result.reconciliation_required) == ("closed", "EXTRACTION_INTERRUPTED", True)
    assert result.provider_exposure == {
        None: "none", "admitted": "unresolved", "completed": "recorded_outcomes", "running": "unresolved",
    }[provider_state]
    assert (job.status, job.execution_generation, reservation.state) == ("FAILED", 2, "processing")
    assert recovery.recover_job(job.id).action == "unchanged"
    assert db_session.get(UserEntitlement, principal.user_id).reserved == 1


def claim_index(db_session, owned):
    _, _, reservation, job, settings = owned
    return authority.claim_phase(db_session, job, reservation, "index", settings, f"index:{job.id}")


@pytest.mark.parametrize("failure", ["before_upsert", "after_upsert", "after_readback", "before_sql", "after_sql", "completion"])
def test_interrupted_index_reclaims_receipts_and_publishes_a_new_generation(
    db_session, owned, recovery_clock, monkeypatch, failure,
):
    principal, project, reservation, job, settings = owned
    monkeypatch.setattr(settings, "ingestion_index_lease_seconds", 30, raising=False)
    move_to_index(db_session, job, reservation)
    old = claim_index(db_session, owned)
    original_receipts = {slot: db_session.get(ExtractionReceipt, (job.id, slot)).source_fingerprint
                         for slot in ("content_1", "content_2")}
    old_chunk = owned_chunk(old)
    client = None
    if failure in {"after_upsert", "after_readback"}:
        from qdrant_client import QdrantClient
        from qdrant_client.models import Distance, PointStruct, VectorParams

        client = QdrantClient(":memory:")
        client.create_collection("staged", vectors_config=VectorParams(size=2, distance=Distance.COSINE))
        client.upsert("staged", [PointStruct(id=old_chunk.qdrant_point_id, vector=[1.0, 0.0])])
        if failure == "after_readback":
            assert client.retrieve("staged", [old_chunk.qdrant_point_id])
    with authority.execution_scope(old):
        if failure in {"after_sql", "completion"}:
            assert storage.publish_rag_index(project, [old_chunk], [])
        elif failure == "before_sql":
            incomplete = old_chunk.model_copy(update={"qdrant_point_id": None})
            with pytest.raises(authority.ExecutionRejected):
                storage.publish_rag_index(project, [incomplete], [])
        if failure == "completion":
            job_runtime.transition_job(job.id, Status.INDEXING)
            with monkeypatch.context() as patch:
                def fail_settlement(session, *args):
                    session.flush()
                    raise RuntimeError("terminal transaction rolled back")
                patch.setattr(job_runtime, "complete_reserved_analysis", fail_settlement)
                with pytest.raises(RuntimeError, match="terminal transaction"):
                    job_runtime.complete_indexed_job(job.id, project, Status.PARTIAL_READY)
        if failure in {"after_sql", "completion"}:
            with pytest.raises(job_runtime.WorkerTaskFailedError, match="local recovery"):
                job_runtime.retry_or_fail_job(
                    SimpleNamespace(), job_id=job.id, project_id=project,
                    exc=OperationFailure(Failure("INDEX_COMPLETION_INTERRUPTED", "indexing", "completion",
                                                 "Local indexing interrupted.", retryable=True)),
                    error_code="INDEXING_FAILED", fallback_message="Local indexing interrupted.",
                )
        else:
            recovery_clock.now = authority._utc(job.lease_expires_at)
    previous = storage.get_rag_chunks(project)
    old_digest = job.index_publication_digest
    result = recovery.recover_job(job.id, settings=settings)
    assert result.action == "index_requeued"
    assert result.reason == ("INDEX_PUBLICATION_REBUILD" if old_digest else "INDEX_INTERRUPTION_REBUILD")
    assert storage.get_rag_chunks(project) == previous and job.index_publication_digest == old_digest
    assert recovery.recover_job(job.id).action == "unchanged"
    new = claim_index(db_session, owned)
    assert new.generation == old.generation + 1 and new.extraction_generation == old.extraction_generation == 1
    with authority.execution_scope(old), pytest.raises(authority.ExecutionRejected):
        storage.publish_rag_index(project, [old_chunk], previous)
    new_chunk = owned_chunk(new)
    assert new_chunk.qdrant_point_id != old_chunk.qdrant_point_id
    with authority.execution_scope(new):
        assert storage.publish_rag_index(project, [new_chunk], previous)
        job_runtime.transition_job(job.id, Status.INDEXING)
        job_runtime.complete_indexed_job(job.id, project, Status.PARTIAL_READY)
        job_runtime.complete_indexed_job(job.id, project, Status.PARTIAL_READY)
    if client is not None:
        assert client.retrieve("staged", [old_chunk.qdrant_point_id])
        client.close()
    assert reservation.state == "completed" and db_session.get(UserEntitlement, principal.user_id).consumed == 1
    assert {slot: db_session.get(ExtractionReceipt, (job.id, slot)).source_fingerprint
            for slot in original_receipts} == original_receipts
    assert result.provider_exposure == "none"


@pytest.mark.parametrize("condition", ["budget", "deadline", "active", "changed", "missing", "another_generation", "multiple"])
def test_index_recovery_limits_and_lineage(db_session, owned, recovery_clock, monkeypatch, condition):
    _, project, reservation, job, settings = owned
    monkeypatch.setattr(settings, "ingestion_index_lease_seconds", 30, raising=False)
    outbox = move_to_index(db_session, job, reservation)
    claim = claim_index(db_session, owned)
    if condition != "active":
        recovery_clock.now = authority._utc(job.lease_expires_at)
    if condition == "budget":
        job.retry_count = 2
    if condition == "deadline":
        recovery_clock.now = authority._utc(job.execution_deadline_at)
    receipt = db_session.get(ExtractionReceipt, (job.id, "content_1"))
    if condition == "changed":
        db_session.get(MetadataSnapshot, receipt.snapshot_id).title = "Changed source"
    elif condition == "missing":
        db_session.delete(receipt)
    elif condition == "another_generation":
        receipt.execution_generation = claim.generation
    db_session.flush()
    result = recovery.recover_job(job.id, settings=settings)
    if condition == "active":
        assert result.action == "unchanged" and job.status == "EMBEDDING" and job.retry_count == 0
    elif condition == "multiple":
        assert result.action == "index_requeued"
        for generation in (3, 4):
            assert outbox.state == "pending"
            recovered = claim_index(db_session, owned)
            assert recovered.generation == generation and recovered.extraction_generation == receipt.execution_generation == 1
            recovery_clock.now = authority._utc(job.lease_expires_at)
            result = recovery.recover_job(job.id, settings=settings)
        assert result.reason == "INDEX_RECOVERY_EXHAUSTED" and job.retry_count == 2
    else:
        assert result.action == "closed" and result.reason == {
            "budget": "INDEX_RECOVERY_EXHAUSTED", "deadline": "EXECUTION_EXPIRED",
            "changed": "EXTRACTION_RECEIPT_REVISION_MISMATCH", "missing": "EXTRACTION_RECEIPT_MISSING",
            "another_generation": "EXTRACTION_RECEIPT_EXECUTION_MISMATCH",
        }[condition]
        assert not storage.get_rag_chunks(project)
    assert reservation.state == "processing"


def test_recovery_rebuilds_verified_publication_through_the_index_worker(
    db_session, owned, recovery_clock, offline_vector_index, monkeypatch,
):
    from app.rag import chunk_builder, index_compatibility, indexing_service
    from app.services import metric_source_service as metrics
    from app.workers import indexing_tasks
    from app.extraction import bounded_provider

    principal, project, reservation, job, settings = owned
    for module, names in (
        (chunk_builder, ("get_project_detail_record", "get_transcript_segments")),
        (index_compatibility, ("list_video_records", "list_metric_source_records", "get_transcript_segments")),
        (indexing_service, ("get_project_record", "get_rag_chunks", "publish_rag_index")),
        (indexing_tasks, ("list_video_records",)),
        (metrics, ("get_project_record", "list_video_records", "list_metric_source_records", "upsert_metric_source_record")),
    ):
        for name in names:
            monkeypatch.setattr(module, name, getattr(storage, name))
    monkeypatch.setattr(indexing_service, "build_project_chunks", chunk_builder.build_project_chunks)
    monkeypatch.setattr(indexing_service, "read_source_snapshot", index_compatibility.read_source_snapshot)
    monkeypatch.setattr(owned_execution, "get_settings", lambda: settings)
    monkeypatch.setattr(bounded_provider, "request", lambda *args: pytest.fail("Recovery requested paid extraction."))
    from tests.extraction_receipt_fixtures import persist_slot
    for slot in ("content_1", "content_2"):
        persist_slot(project, slot)
    metrics.ensure_public_metric_records(project)
    owned_execution.queue_index(reservation.id, job.id)
    with monkeypatch.context() as patch:
        def failed_completion(*args):
            raise OperationFailure(Failure("INDEX_COMPLETION_INTERRUPTED", "indexing", "completion",
                                           "Completion interrupted after verified publication.", retryable=True))
        patch.setattr(indexing_tasks, "complete_indexed_job", failed_completion)
        with pytest.raises(job_runtime.WorkerTaskFailedError, match="local recovery"):
            indexing_tasks.index_project_task.run(job.id)
    previous = storage.get_rag_chunks(project)
    assert previous and job.index_publication_digest and reservation.state == "processing"
    assert recovery.recover_job(job.id, settings=settings).reason == "INDEX_PUBLICATION_REBUILD"
    assert indexing_tasks.index_project_task.run(job.id)["status"] == "PARTIAL_READY"
    current = storage.get_rag_chunks(project)
    previous_ids = {row["qdrant_point_id"] for row in previous}
    ids = {row["qdrant_point_id"] for row in current}
    assert ids and previous_ids.isdisjoint(ids)
    qdrant = offline_vector_index.client
    collection = indexing_service.get_settings().qdrant_collection
    assert {point.id for point in qdrant.retrieve(collection, sorted(previous_ids | ids))} == previous_ids | ids
    assert reservation.state == "completed" and db_session.get(UserEntitlement, principal.user_id).consumed == 1

"""Real metric construction and durable worker decisions with offline transports."""

from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from qdrant_client.http.exceptions import ResponseHandlingException
from sqlalchemy import select

from app.core.failures import Failure, OperationFailure
from app.core.indexing_failures import IndexingFailure, classify_index_failure
from app.db.models.account import BudgetAccount, DispatchOutbox, ProviderOperation, UsageEvent, UserEntitlement
from app.db.models.project import Project
from app.db.repositories import storage_repository as storage
from app.models.rag import RetrieveRequest
from app.rag import chunk_builder, index_compatibility, indexing_service, retrieval_service
from app.schemas.retrieval import RetrievalMode
from app.services import execution_authority as authority, execution_recovery as recovery, metric_source_service as metrics
from app.services import qdrant_service
from app.services.hash_service import hash_payload
from app.workers import indexing_tasks, job_runtime, owned_execution
from tests.extraction_receipt_fixtures import PRODUCTION_READBACK_TIMESTAMP, PRODUCTION_TIMESTAMP, persist_slot
from tests.unit.test_bounded_extraction import owned, unclaimed  # noqa: F401
from tests.unit.test_execution_authority import local_boundaries  # noqa: F401
from tests.unit.test_execution_recovery import recovery_clock, claim_index  # noqa: F401


@pytest.fixture
def index_work(db_session, owned, recovery_clock, offline_vector_index, monkeypatch, request):
    return prepare_index_work(db_session, owned, monkeypatch, reservation_has_uncertainty=(
        getattr(request, "param", None) == "uncertain"
    ), caption_end=PRODUCTION_TIMESTAMP if getattr(request, "param", None) == "timed" else None)


def prepare_index_work(db_session, owned, monkeypatch, *, reservation_has_uncertainty=False, caption_end=None):
    principal, project, reservation, job, settings = owned
    monkeypatch.setattr(settings, "indexing_recovery_max_attempts", 2, raising=False)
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
    monkeypatch.setattr(job_runtime, "get_settings", lambda: settings)
    from app.extraction import bounded_provider
    monkeypatch.setattr(bounded_provider, "request", lambda *args: pytest.fail("Indexing repeated paid extraction"))
    for slot in ("content_1", "content_2"):
        if slot == "content_1" and caption_end is not None:
            persist_slot(project, slot, captions=True, caption_end=caption_end)
        else:
            persist_slot(project, slot)
    metrics.ensure_public_metric_records(project)
    if reservation_has_uncertainty:
        from app.extraction import accounting
        from tests.unit.test_bounded_extraction import admit
        identifier = admit(db_session, owned)
        accounting.claim(db_session, identifier, principal)
    owned_execution.queue_index(reservation.id, job.id)
    return owned


def fail_worker(work, failure):
    _, project, _, job, _ = work
    return job_runtime.retry_or_fail_job(
        SimpleNamespace(), job_id=job.id, project_id=project, exc=failure,
        error_code="INDEXING_FAILED", fallback_message="Background evidence indexing failed.",
    )


def test_index_metrics_are_read_only_and_worker_completes_once(db_session, index_work, monkeypatch):
    principal, project, reservation, job, _ = index_work
    before = storage.list_metric_source_records(project)
    monkeypatch.setattr(metrics, "upsert_metric_source_record", lambda **_: pytest.fail("Index metric read wrote SQL"))
    assert indexing_tasks.index_project_task.run(job.id)["status"] == "PARTIAL_READY"
    assert storage.list_metric_source_records(project) == before
    assert any("Metric Source Resolver:" in row["text"] for row in storage.get_rag_chunks(project))
    assert job.index_publication_digest and job.lease_expires_at is None
    assert reservation.state == "completed"
    assert indexing_tasks.index_project_task.run(job.id) == {"status": "PARTIAL_READY"}
    entitlement = db_session.get(UserEntitlement, principal.user_id)
    assert (entitlement.reserved, entitlement.consumed) == (0, 1)
    assert db_session.scalars(select(ProviderOperation)).all() == []
    assert len(db_session.scalars(select(UsageEvent).where(
        UsageEvent.kind == "analysis_completed", UsageEvent.reference_id == reservation.id,
    )).all()) == 1


@pytest.mark.parametrize("index_work", ["timed"], indirect=True)
@pytest.mark.parametrize("corrupt", [False, True])
def test_worker_timestamp_readback_preserves_publication_and_citations(
    db_session, index_work, offline_vector_index, monkeypatch, caplog, corrupt,
):
    principal, project, reservation, job, _ = index_work
    client = offline_vector_index.client
    collection = indexing_service.get_settings().qdrant_collection
    original_upsert = indexing_service.upsert_chunk_vectors
    returned = PRODUCTION_READBACK_TIMESTAMP + 1 if corrupt else PRODUCTION_READBACK_TIMESTAMP
    altered_ids = []

    def simulate_timestamp_readback(chunks, vectors):
        update = original_upsert(chunks, vectors)
        for chunk in chunks:
            if chunk.source_type == "transcript":
                assert chunk.end_time.hex() == PRODUCTION_TIMESTAMP.hex()
                altered_ids.append(chunk.qdrant_point_id)
        assert altered_ids
        client.set_payload(collection, {"end_time": returned}, altered_ids, wait=True)
        return update

    monkeypatch.setattr(indexing_service, "upsert_chunk_vectors", simulate_timestamp_readback)
    if corrupt:
        with pytest.raises(job_runtime.WorkerTaskFailedError, match="local recovery"):
            indexing_tasks.index_project_task.run(job.id)
        event = next(row for row in caplog.records if row.msg == "indexing.failed")
        stats = event.diagnostic_fields["vector_readback"]
        assert event.failure.code == "INDEX_VERIFICATION_FAILED"
        assert stats["rejections"] == {"mismatched_payload_values": len(altered_ids)}
        assert stats["samples"][0]["fields"] == [{
            "field": "end_time", "expected_type": "float", "returned_type": "float",
        }]
        assert storage.get_rag_chunks(project) == [] and job.index_publication_digest is None
        assert reservation.state == "processing"
        assert db_session.get(UserEntitlement, principal.user_id).consumed == 0
        return

    assert indexing_tasks.index_project_task.run(job.id)["status"] == "PARTIAL_READY"
    assert all(row.msg != "indexing.failed" for row in caplog.records)
    published = storage.get_rag_chunks(project)
    assert job.index_publication_digest == hash_payload(published)
    assert reservation.state == "completed"
    assert db_session.get(UserEntitlement, principal.user_id).consumed == 1
    stats = qdrant_service.ReadbackDiagnostics("test", len(published), 2)
    accepted = qdrant_service.read_compatible_vectors(published, offline_vector_index.compatibility, diagnostics=stats)
    assert set(accepted) == {row["qdrant_point_id"] for row in published} and not stats.rejections
    assert all(p.payload["end_time"].hex() == PRODUCTION_READBACK_TIMESTAMP.hex()
               for p in client.retrieve(collection, altered_ids, with_payload=True))

    for name in ("get_project_record", "get_rag_chunks"):
        monkeypatch.setattr(retrieval_service, name, getattr(storage, name))
    monkeypatch.setattr(retrieval_service, "read_source_snapshot", index_compatibility.read_source_snapshot)
    response = retrieval_service.retrieve_project_chunks(project, RetrieveRequest(
        query="synthetic caption with support", purpose="evidence_search",
        source_type="transcript", retrieval_mode=RetrievalMode.TRANSCRIPT_DEEP,
    ))
    assert response.diagnostics.vector_index_status == "ready"
    assert response.diagnostics.vector_matches == len(altered_ids)
    citations = {row["chunk_id"]: row for row in published if row["qdrant_point_id"] in altered_ids}
    assert response.results
    for hit in response.results:
        authoritative = citations[hit.chunk_id]
        assert hit.start_time == authoritative["start_time"]
        assert hit.end_time.hex() == authoritative["end_time"].hex() == PRODUCTION_TIMESTAMP.hex()
        assert hit.citation_label == authoritative["citation_label"]


@pytest.mark.parametrize("damage", ["generation", "owner", "project", "lease", "outbox", "reservation"])
def test_metric_read_rejects_invalid_index_authority(db_session, index_work, recovery_clock, damage):
    _, project, reservation, job, _ = index_work
    claim = claim_index(db_session, index_work)
    if damage == "generation":
        claim = replace(claim, generation=claim.generation - 1)
    elif damage == "owner":
        claim = replace(claim, user_id="another-owner")
    elif damage == "project":
        claim = replace(claim, project_id="another-project")
    elif damage == "lease":
        recovery_clock.now = authority._utc(job.lease_expires_at)
    elif damage == "outbox":
        db_session.get(DispatchOutbox, claim.outbox_id).state = "closed"
    else:
        reservation.state = "needs_reconciliation"
    db_session.flush()
    with authority.execution_scope(claim), pytest.raises(authority.ExecutionRejected):
        chunk_builder._metric_source_text(project, "youtube", "content_1")
    assert storage.get_rag_chunks(project) == []


def test_index_claim_still_cannot_write_extraction_metrics(db_session, index_work, caplog):
    _, project, _, _, _ = index_work
    claim = claim_index(db_session, index_work)
    with authority.execution_scope(claim), pytest.raises(authority.ExecutionRejected) as error:
        storage.upsert_metric_source_record(project_id=project)
    assert error.value.failure.code == "EXECUTION_CONTEXT_REQUIRED"
    event = next(row for row in caplog.records if row.msg == "execution.authority_rejected")
    assert event.diagnostic_fields["expected_execution_phase"] == "extraction"
    assert event.diagnostic_fields["execution_phase"] == "index"


def test_metric_database_failure_is_not_optional_content(monkeypatch):
    def fail(*args):
        raise RuntimeError("synthetic persistence failure")
    monkeypatch.setattr(chunk_builder, "get_metric_summary", fail)
    with pytest.raises(RuntimeError):
        chunk_builder._metric_source_text("fixture", "youtube")


def test_qdrant_tls_failure_recovers_without_extraction(db_session, index_work, monkeypatch, caplog):
    principal, project, reservation, job, settings = index_work
    original = indexing_service.ensure_qdrant_collection
    def unavailable(*args):
        raise ResponseHandlingException(httpx.ConnectError("synthetic TLS failure"))
    monkeypatch.setattr(indexing_service, "ensure_qdrant_collection", unavailable)
    with pytest.raises(job_runtime.WorkerTaskFailedError, match="local recovery"):
        indexing_tasks.index_project_task.run(job.id)
    assert (job.status, job.error_code, reservation.state) == ("EMBEDDING", "VECTOR_STORE_UNAVAILABLE", "processing")
    failed = next(row for row in caplog.records if row.msg == "worker.operation_failed")
    assert (failed.failure.stage, failed.failure.retryable) == ("collection_validation", True)
    assert recovery.recover_job(job.id, settings=settings).action == "index_requeued"
    monkeypatch.setattr(indexing_service, "ensure_qdrant_collection", original)
    assert indexing_tasks.index_project_task.run(job.id)["status"] == "PARTIAL_READY"
    assert reservation.state == "completed" and db_session.get(UserEntitlement, principal.user_id).consumed == 1
    assert db_session.scalars(select(ProviderOperation)).all() == []


@pytest.mark.parametrize("failure", [
    OperationFailure(Failure("INDEX_INCOMPATIBLE", "indexing", "collection_validation", "Incompatible index.", retryable=False)),
    authority.ExecutionRejected(Failure("EXECUTION_CONTEXT_REQUIRED", "execution", "metric_source_persistence", "Invalid phase.", retryable=False)),
])
def test_nonrecoverable_failure_closes_and_releases_exactly_once(db_session, index_work, failure):
    principal, project, reservation, job, _ = index_work
    claim = claim_index(db_session, index_work)
    before = {row.id: row.reserved_usd for row in db_session.scalars(select(BudgetAccount)).all()}
    with authority.execution_scope(claim), pytest.raises(job_runtime.WorkerTaskFailedError):
        fail_worker(index_work, failure)
    assert (job.status, job.error_code, reservation.state, job.lease_expires_at) == ("FAILED", failure.failure.code, "failed", None)
    assert db_session.get(Project, project).status == "failed"
    assert job.execution_generation == claim.generation + 1
    entitlement = db_session.get(UserEntitlement, principal.user_id)
    assert (entitlement.reserved, entitlement.consumed) == (0, 0)
    assert {row.id: row.reserved_usd for row in db_session.scalars(select(BudgetAccount)).all()} == before
    assert indexing_tasks.index_project_task.run(job.id) == {"status": "FAILED"}
    assert len(db_session.scalars(select(UsageEvent).where(
        UsageEvent.kind == "analysis_failed", UsageEvent.reference_id == reservation.id,
    )).all()) == 1


def test_stale_worker_cannot_end_or_settle_recovered_generation(db_session, index_work):
    _, project, reservation, job, settings = index_work
    old = claim_index(db_session, index_work)
    with authority.execution_scope(old), pytest.raises(job_runtime.WorkerTaskFailedError):
        fail_worker(index_work, OperationFailure(Failure(
            "VECTOR_STORE_UNAVAILABLE", "indexing", "collection_validation", "Connection unavailable.", retryable=True,
        )))
    assert recovery.recover_job(job.id, settings=settings).action == "index_requeued"
    live = claim_index(db_session, index_work)
    with authority.execution_scope(old), pytest.raises(job_runtime.WorkerTaskFailedError):
        fail_worker(index_work, OperationFailure(Failure("INDEX_INCOMPATIBLE", "indexing", "collection_validation", "Invalid.", retryable=False)))
    assert job.execution_generation == live.generation and job.status == "EMBEDDING" and reservation.state == "processing"
    with authority.execution_scope(live):
        authority.checkpoint(project, "still_authorized", "index")


@pytest.mark.parametrize("index_work", ["uncertain"], indirect=True)
def test_terminal_failure_preserves_uncertain_provider_money_and_credit(db_session, index_work):
    principal, _, reservation, job, _ = index_work
    claim = claim_index(db_session, index_work)
    before = {row.id: row.reserved_usd for row in db_session.scalars(select(BudgetAccount)).all()}
    with authority.execution_scope(claim), pytest.raises(job_runtime.WorkerTaskFailedError):
        fail_worker(index_work, OperationFailure(Failure(
            "INDEX_INCOMPATIBLE", "indexing", "collection_validation", "Invalid index.", retryable=False,
        )))
    assert job.status == "FAILED" and job.lease_expires_at is None
    assert reservation.state == "needs_reconciliation"
    assert db_session.get(UserEntitlement, principal.user_id).reserved == 1
    assert db_session.scalar(select(ProviderOperation)).state == "running"
    assert {row.id: row.reserved_usd for row in db_session.scalars(select(BudgetAccount)).all()} == before


def test_terminal_settlement_failure_rolls_back_execution_and_credit(db_session, index_work, monkeypatch):
    from app.services import usage_reconciliation
    principal, project, reservation, job, _ = index_work
    claim = claim_index(db_session, index_work)
    lease = job.lease_expires_at
    def unavailable(*args, **kwargs):
        raise RuntimeError("Synthetic settlement persistence failure")
    monkeypatch.setattr(usage_reconciliation, "_credit_decision", unavailable)
    with authority.execution_scope(claim), pytest.raises(job_runtime.WorkerTaskFailedError) as error:
        fail_worker(index_work, OperationFailure(Failure(
            "INDEX_INCOMPATIBLE", "indexing", "collection_validation", "Invalid index.", retryable=False,
        )))
    assert isinstance(error.value.recording_error, RuntimeError)
    assert job.status == "EMBEDDING" and job.execution_generation == claim.generation
    assert authority._utc(job.lease_expires_at) == authority._utc(lease) and job.completed_at is None
    assert reservation.state == "processing" and db_session.get(UserEntitlement, principal.user_id).reserved == 1
    assert db_session.scalar(select(UsageEvent.id).where(
        UsageEvent.reference_id == reservation.id, UsageEvent.kind == "analysis_failed",
    )) is None


def test_verified_publication_protects_credit_on_terminal_failure(
    db_session, index_work, offline_vector_index, monkeypatch,
):
    from app.db.repositories.extraction_receipt_repository import verify_receipts, verified_publication_digest
    from app.services import qdrant_service, usage_reconciliation

    principal, project, reservation, job, _ = index_work
    claim = claim_index(db_session, index_work)
    monkeypatch.setattr(usage_reconciliation, "database_session", job_runtime.database_session)
    money = {row.id: row.reserved_usd for row in db_session.scalars(select(BudgetAccount)).all()}
    assert db_session.scalar(select(ProviderOperation.id)) is None
    with authority.execution_scope(claim):
        # Exercise vector write/readback and receipt-backed SQL publication, not
        # merely a synthetic digest or a metric-construction bypass.
        assert indexing_service.index_project(project, raise_on_failure=True).status == "indexed"
        records = storage.get_rag_chunks(project)
        assert records and all(row["publication_id"] == claim.publication_id for row in records)
        assert len(qdrant_service.read_compatible_vectors(records, offline_vector_index.compatibility)) == len(records)
        accepted = verify_receipts(db_session, claim, db_session.get(Project, project), "publication_fixture")
        assert set(accepted) == {"content_1", "content_2"}
        digest = job.index_publication_digest
        assert digest == verified_publication_digest(db_session, claim, accepted, "publication_fixture")
        with pytest.raises(job_runtime.WorkerTaskFailedError):
            fail_worker(index_work, OperationFailure(Failure(
                "INDEX_INCOMPATIBLE", "indexing", "completion", "Invalid index.", retryable=False,
            )))
    # Reload transaction-visible state so the balance assertion is independent
    # of objects retained by the worker's SQLAlchemy identity map.
    db_session.expire_all()
    assert job.status == "FAILED" and job.index_publication_digest == digest
    entitlement = db_session.get(UserEntitlement, principal.user_id)
    assert (reservation.state, entitlement.reserved, entitlement.consumed) == ("needs_reconciliation", 1, 0)
    for _ in range(2):
        decision = usage_reconciliation.reconcile_failed_reservation(reservation.id, owner_user_id=principal.user_id)
        assert (decision.reason, decision.changed, decision.credits_released) == (
            "publication_or_completion_protected", False, 0,
        )
    assert (reservation.state, entitlement.reserved, entitlement.consumed) == ("needs_reconciliation", 1, 0)
    assert storage.get_rag_chunks(project) == records and job.index_publication_digest == digest
    assert {row.id: row.reserved_usd for row in db_session.scalars(select(BudgetAccount)).all()} == money
    assert db_session.scalar(select(UsageEvent.id).where(
        UsageEvent.reference_id == reservation.id,
        UsageEvent.kind.in_(("analysis_failed", "analysis_completed", "automatic_credit_release")),
    )) is None


def test_exhausted_recovery_closes_current_failure_immediately(db_session, index_work):
    _, _, reservation, job, settings = index_work
    claim = claim_index(db_session, index_work)
    job.retry_count = settings.indexing_recovery_max_attempts
    db_session.flush()
    with authority.execution_scope(claim), pytest.raises(job_runtime.WorkerTaskFailedError):
        fail_worker(index_work, OperationFailure(Failure(
            "VECTOR_STORE_UNAVAILABLE", "indexing", "collection_validation", "Connection unavailable.", retryable=True,
        )))
    assert job.status == "FAILED" and job.error_code == "VECTOR_STORE_UNAVAILABLE"
    assert job.lease_expires_at is None and reservation.state == "failed"


@pytest.mark.parametrize("ended", ["deadline", "attempts", "deterministic"])
def test_maintenance_closes_unrecoverable_index(db_session, index_work, recovery_clock, ended):
    _, project, _, job, settings = index_work
    claim_index(db_session, index_work)
    recovery_clock.now = authority._utc(job.lease_expires_at)
    if ended == "deadline":
        recovery_clock.now = authority._utc(job.execution_deadline_at)
    elif ended == "attempts":
        job.retry_count = settings.indexing_recovery_max_attempts
    else:
        job.error_code = "INDEX_INCOMPATIBLE"
    db_session.flush()
    result = recovery.recover_job(job.id, settings=settings)
    assert result.action == "closed" and job.status == "FAILED" and job.lease_expires_at is None
    assert db_session.get(Project, project).status == "failed"
    assert recovery.recover_job(job.id, settings=settings).action == "unchanged"


def test_internal_failure_and_public_response_preserve_contract(offline_vector_index, monkeypatch):
    def fail(*args):
        raise ResponseHandlingException(httpx.ConnectError("private diagnostic"))
    monkeypatch.setattr(indexing_service, "ensure_qdrant_collection", fail)
    assert indexing_service.index_project(offline_vector_index.project_id).status == "failed"
    with pytest.raises(IndexingFailure) as error:
        indexing_service.index_project(offline_vector_index.project_id, raise_on_failure=True)
    assert (error.value.failure.code, error.value.failure.stage, error.value.failure.retryable) == (
        "VECTOR_STORE_UNAVAILABLE", "collection_validation", True,
    )
    assert "private diagnostic" not in str(error.value)
    assert classify_index_failure(ResponseHandlingException(ValueError("bad JSON")), "collection_validation").retryable is False

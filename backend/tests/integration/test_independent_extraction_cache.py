from datetime import UTC, datetime, timedelta
from decimal import Decimal
import logging

import httpx
import pytest
from sqlalchemy import select

from app.db.models.account import BudgetAccount, ProviderOperation
from app.db.models.extraction_receipt import ExtractionReceipt
from app.db.models.metadata_snapshot import MetadataSnapshot
from app.db.repositories import storage_repository as storage
from app.db.repositories.content_item_repository import ContentItemRepository
from app.db.repositories.extraction_receipt_repository import verify_receipts
from app.db.repositories.transcript_repository import TranscriptRepository
from app.extraction import accounting, bounded_provider, cache
from app.models.video import TranscriptSegment, VideoExtractionResult
from app.services import execution_authority as authority, project_service
from app.services.evidence_quality import validate_extraction
from tests.integration.test_historical_source_admission import ALIAS, admission, draft, historical_operation, owner_scope, submit
from tests.unit.test_account_entitlements import account
from tests.unit.test_bounded_extraction import URL, fake_transport, metadata, owned, unclaimed
from tests.unit.test_execution_authority import local_boundaries


def seed(session, owner, config, *, transcript=True, metadata_age=1, transcript_age=1, defect=None):
    project = draft(session, owner)
    meta = bounded_provider._normalized_metadata(project, "content_1", "youtube", URL, URL, metadata(), config)
    when = lambda hours: (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    cache.capture_metadata(meta, URL, 30, meta._capture["provenance"], captured_at=when(metadata_age))
    if transcript:
        meta.transcript_language = "en"
        meta.transcript_source = "supadata_platform_captions"
        provenance = {**meta._capture["provenance"], "caption_track_language": "en"}
        if defect == "policy":
            provenance["extraction_policy"] = "retired-caption-policy"
        meta.transcript_evidence = {"extracted_at": when(transcript_age), "provenance": provenance}
    result = validate_extraction(VideoExtractionResult(metadata=meta, transcript_segments=[TranscriptSegment(
        segment_index=0, start_time=0, end_time=8, text="Example captions for cache verification.",
    )] if transcript else []))
    item, snapshot = storage._write_metadata(session, project, result.metadata, "content_1", URL)
    TranscriptRepository(session).replace(project_id=project, content_item_id=item.id, slot="content_1",
                                          platform="youtube", segments=result.transcript_segments)
    content, metadata_hash, transcript_hash = project_service._cache_hashes(result)
    cache.seal_snapshot(snapshot, meta, URL, metadata_hash=metadata_hash, transcript_hash=transcript_hash)
    ContentItemRepository(session).set_cache_identity(item.id, content_hash=content, metadata_hash=metadata_hash,
                                                     transcript_hash=transcript_hash)
    if defect == "malformed":
        snapshot.raw_payload = []
    elif defect == "metadata_hash":
        item.metadata_hash = "0" * 64
    elif defect == "missing_metadata_hash":
        item.metadata_hash = None
    elif defect == "transcript_hash":
        item.transcript_hash = "0" * 64
    from app.db.models.project import Project
    session.get(Project, project).status = "failed"
    session.flush()
    return item, snapshot


def mock_video(monkeypatch, calls, *, duration=30, transport_failure=False):
    def handler(request):
        kind = request.url.path.rsplit("/", 1)[-1]
        calls.append(kind)
        if kind == "metadata":
            return httpx.Response(200, json=dict(metadata(), media={"duration": duration}))
        if transport_failure:
            raise httpx.ReadTimeout("synthetic failure")
        return httpx.Response(200, json={"lang": "en", "content": [{"text": "New captions", "offset": 0, "duration": 8000}]})

    fake_transport(monkeypatch, handler)


@pytest.mark.parametrize("mode,calls_expected", [
    ("miss", ["metadata", "transcript"]), ("full", []), ("metadata", ["transcript"]),
    ("transcript", ["metadata"]), ("older", []), ("other_owner", ["metadata", "transcript"]),
    ("duration", ["metadata", "transcript"]), ("metadata_hash", ["metadata"]),
    ("missing_metadata_hash", ["metadata"]),
    ("transcript_hash", ["transcript"]), ("expired", ["metadata", "transcript"]),
    ("policy", ["transcript"]), ("expired_transcript", ["transcript"]), ("split_sources", []),
])
def test_independent_cache_provider_counts(db_session, owned, local_boundaries, monkeypatch, caplog, mode, calls_expected):
    owner, project, reservation, job, config = owned
    monkeypatch.setattr(project_service, "get_settings", lambda: config)
    monkeypatch.setattr(project_service, "update_content_cache_observation", storage.update_content_cache_observation)
    original = None
    if mode != "miss":
        source_owner = account(db_session) if mode == "other_owner" else owner
        with authority.execution_scope(None), owner_scope(source_owner):
            _, snapshot = seed(db_session, source_owner, config, transcript=mode != "metadata",
                               metadata_age=48 if mode in {"transcript", "duration", "expired"} else 1,
                               transcript_age=48 if mode in {"expired", "expired_transcript", "split_sources"} else 1, defect=mode)
            original = dict(snapshot.raw_payload)
            if mode == "older":
                _, newer = seed(db_session, owner, config, defect="malformed")
                newer.captured_at = snapshot.captured_at + timedelta(seconds=1)
            if mode == "split_sources":
                _, transcript_snapshot = seed(db_session, owner, config, metadata_age=48)
                original["transcript_evidence"] = transcript_snapshot.raw_payload["transcript_evidence"]
    calls = []
    mock_video(monkeypatch, calls, duration=40 if mode == "duration" else 30)
    with caplog.at_level(logging.INFO):
        project_service._extract_and_store_platform(project, "content_1", "youtube", URL)
    assert calls == calls_expected
    operations = db_session.scalars(select(ProviderOperation).where(ProviderOperation.reservation_id == reservation.id)).all()
    assert len(operations) == len(calls) and all(operation.state == "completed" for operation in operations)
    assert {op.kind for op in operations} == {"extraction_metadata" if call == "metadata" else "extraction" for call in calls}
    assert db_session.get(BudgetAccount, owner.user_id).reserved_usd == Decimal(".01") * len(calls)
    assert db_session.get(BudgetAccount, "global").reserved_usd == Decimal(".01") * len(calls)
    receipt = db_session.get(ExtractionReceipt, (job.id, "content_1"))
    assert receipt.reused_cache == (len(calls) < 2)
    accepted = db_session.get(MetadataSnapshot, receipt.snapshot_id)
    assert accepted.raw_payload.get("metadata_checkpoint") is None
    if "metadata" not in calls:
        assert accepted.raw_payload[cache.METADATA_CAPTURE]["captured_at"] == original[cache.METADATA_CAPTURE]["captured_at"]
    if "transcript" not in calls:
        assert accepted.raw_payload["transcript_evidence"]["extracted_at"] == original["transcript_evidence"]["extracted_at"]
    if mode == "metadata":
        assert operations[0].provider_details["metadata_preflight_snapshot_id"] != receipt.snapshot_id
    assert any(getattr(record, "diagnostic_fields", {}).get("provider_requests_avoided") == 2 - len(calls)
               for record in caplog.records)
    if mode == "older":
        assert any(getattr(record, "diagnostic_fields", {}).get("older_cache_selected") for record in caplog.records)


def test_candidate_guard_stops_at_bound(db_session, owned):
    owner, _, _, _, config = owned
    _, older = seed(db_session, owner, config)
    # Establish ordering independently of OS clock resolution and the UUID tie-breaker.
    for index in range(storage.CACHE_CANDIDATE_LIMIT):
        _, newer = seed(db_session, owner, config, defect="malformed")
        newer.captured_at = older.captured_at + timedelta(seconds=index + 1)
    db_session.flush()
    candidates = storage.read_extraction_candidates(db_session, URL, "youtube", owner.user_id)
    assert len(candidates) == storage.CACHE_CANDIDATE_LIMIT and all(candidate is None for candidate in candidates)
    assert not project_service.has_reusable_extraction(db_session, URL, "youtube", config)


def test_metadata_survives_transport_failure_without_receipt(db_session, owned, local_boundaries, monkeypatch):
    owner, project, reservation, job, config = owned
    calls = []
    mock_video(monkeypatch, calls, transport_failure=True)
    monkeypatch.setattr(project_service, "get_settings", lambda: config)
    with pytest.raises(bounded_provider.ExtractionSafetyError) as error:
        project_service._extract_and_store_platform(project, "content_1", "youtube", URL)
    assert error.value.failure.code == "PROVIDER_TIMEOUT" and calls == ["metadata", "transcript"]
    item = ContentItemRepository(db_session).get_model_by_slot(project, "content_1")
    assert item.extraction_status == "partial" and not item.transcript_available
    assert db_session.get(ExtractionReceipt, (job.id, "content_1")) is None
    assert cache.plan(db_session, URL, "youtube", config).metadata.views == 1234
    from app.db.models.project import Project
    with pytest.raises(authority.ExecutionRejected) as refused:
        verify_receipts(db_session, authority.current_execution.get(), db_session.get(Project, project), "index_handoff")
    assert refused.value.failure.code == "EXTRACTION_RECEIPT_MISSING"
    assert db_session.get(BudgetAccount, owner.user_id).reserved_usd == Decimal(".02")


def test_cache_alias_is_validated_and_rechecked_before_dispatch(db_session, owned, local_boundaries, monkeypatch):
    owner, project, reservation, _, config = owned
    _, source = seed(db_session, owner, config, transcript=False)
    selected = cache.plan(db_session, URL, "youtube", config).metadata
    assert cache.input_url(ALIAS, "youtube", config) == URL
    storage.persist_metadata_checkpoint(project, "content_1", selected, URL, config)
    operation_id = accounting.admit(db_session, owner, project, "content_1", URL, "youtube", "native_transcript", settings=config, rate=False)
    source.raw_payload = dict(source.raw_payload, title="Modified after admission")
    db_session.flush()
    with pytest.raises(accounting.OperationalHTTPError) as error:
        accounting.claim(db_session, operation_id, owner)
    assert error.value.failure.code == "METADATA_PREFLIGHT_REQUIRED"
    assert db_session.get(ProviderOperation, operation_id).state == "admitted"
    assert db_session.scalars(select(ProviderOperation).where(ProviderOperation.reservation_id == reservation.id)).all() == [db_session.get(ProviderOperation, operation_id)]


def test_stale_execution_cannot_checkpoint_metadata(db_session, owned, local_boundaries):
    _, project, _, job, config = owned
    meta = bounded_provider._normalized_metadata(project, "content_1", "youtube", URL, URL, metadata(), config)
    assert authority.invalidate_execution(db_session, authority.current_execution.get())
    with pytest.raises(authority.ExecutionRejected):
        storage.persist_metadata_checkpoint(project, "content_1", meta, URL, config)
    assert ContentItemRepository(db_session).get_model_by_slot(project, "content_1") is None
    assert db_session.get(ExtractionReceipt, (job.id, "content_1")) is None


def test_single_cache_component_cannot_bypass_historical_uncertainty(db_session, admission):
    from app.services.account_usage import balance

    client, config, _, publications = admission
    owner = account(db_session)
    operation, _ = historical_operation(db_session, owner, config)
    assert accounting.settle_outcome(db_session, operation, "unavailable", response_status=404).decision == "conflict"
    seed(db_session, owner, config, transcript=False)
    before = balance(db_session, owner.user_id)
    project = draft(db_session, owner, ALIAS)
    with owner_scope(owner):
        planned = cache.plan(db_session, URL, "youtube", config)
        assert planned.metadata is not None and planned.complete is None
    response = submit(client, owner, project)
    assert (response.status_code, response.json()["code"]) == (409, "HISTORICAL_EXTRACTION_REVIEW")
    assert balance(db_session, owner.user_id) == before and publications == []


def verify_metadata_checkpoint_races(engine, monkeypatch):
    """Exercise both committed outcomes using separate PostgreSQL transactions."""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event
    from uuid import uuid4

    from sqlalchemy.orm import Session
    from app.db.models.account import DispatchOutbox
    from app.db.repositories.job_repository import JobRepository
    from app.services.account_usage import balance, reserve
    from tests.unit.test_bounded_extraction import settings

    config = settings()
    for checkpoint_first in (True, False):
        wrote, invalidating, invalidated = Event(), Event(), Event()

        @contextmanager
        def database():
            with Session(engine, expire_on_commit=False) as session, session.begin():
                yield session

        @contextmanager
        def checkpoint_transaction():
            with database() as session:
                yield session
                if checkpoint_first:
                    wrote.set()
                    assert invalidating.wait(timeout=10)

        with database() as session:
            owner = account(session)
            project = draft(session, owner)
            with owner_scope(owner):
                reservation, _ = reserve(session, owner, project, str(uuid4()))
                job = JobRepository(session).create(project)
                authority.initialize_deadlines(session, job, config)
                reservation.job_id = job.id
                session.add(DispatchOutbox(id=job.id, reservation_id=reservation.id, argument=job.id,
                                           task_name="creatorlens.ingest_project", state="pending"))
                session.flush()
                claim = authority.claim_phase(session, job, reservation, "extraction", config, job.id)
        meta = bounded_provider._normalized_metadata(project, "content_1", "youtube", URL, URL, metadata(), config)

        def checkpoint():
            if not checkpoint_first:
                assert invalidated.wait(timeout=10)
            with owner_scope(owner), authority.execution_scope(claim):
                if checkpoint_first:
                    storage.persist_metadata_checkpoint(project, "content_1", meta, URL, config)
                else:
                    with pytest.raises(authority.ExecutionRejected) as rejected:
                        storage.persist_metadata_checkpoint(project, "content_1", meta, URL, config)
                    assert rejected.value.failure.code == "STALE_EXECUTION"

        def revoke():
            if checkpoint_first:
                assert wrote.wait(timeout=10)
            with owner_scope(owner), database() as session:
                invalidating.set()
                assert authority.invalidate_execution(session, claim)
            invalidated.set()

        with monkeypatch.context() as patch:
            patch.setattr(storage, "database_session", checkpoint_transaction)
            with ThreadPoolExecutor(max_workers=2) as pool:
                writer, revocation = pool.submit(checkpoint), pool.submit(revoke)
                writer.result(timeout=20)
                revocation.result(timeout=20)
        with owner_scope(owner), database() as session:
            item = ContentItemRepository(session).get_model_by_slot(project, "content_1")
            assert (item is not None) == checkpoint_first
            if item is not None:
                assert not item.transcript_available and cache.plan(session, URL, "youtube", config).metadata.views == 1234
            assert session.get(ExtractionReceipt, (job.id, "content_1")) is None
            assert session.scalar(select(ProviderOperation.id).where(ProviderOperation.reservation_id == reservation.id)) is None
            assert balance(session, owner.user_id)["reserved"] == 1

"""Real evidence checkpoints, provider admission and cache with synthetic HTTP."""

import httpx
import pytest
from sqlalchemy import select

from app.db.models.account import ProviderOperation
from app.db.models.extraction_receipt import ExtractionReceipt
from app.db.models.metadata_snapshot import MetadataSnapshot
from app.db.repositories import storage_repository as storage
from app.extraction import bounded_provider as provider, cache, youtube_enrichment as official
from app.services import project_service
from tests.unit.test_bounded_extraction import URL, fake_transport, metadata, owned, unclaimed
from tests.unit.test_execution_authority import local_boundaries


@pytest.fixture(autouse=True)
def sql_cache_observation(monkeypatch):
    monkeypatch.setattr(project_service, "update_content_cache_observation", storage.update_content_cache_observation)


@pytest.mark.parametrize("caption_status", [200, 401, 429, 404])
def test_confirmed_caption_outcome_keeps_verified_metadata(
    db_session, owned, local_boundaries, monkeypatch, caption_status,
):
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path.endswith("metadata"):
            payload = metadata()
            payload["stats"] = {"views": 1234}
            payload.pop("description", None)
            return httpx.Response(200, json=payload)
        return httpx.Response(caption_status, json={"lang": "en", "content": [
            {"text": "Verified synthetic captions.", "offset": 0, "duration": 8000},
        ]})

    fake_transport(monkeypatch, respond)
    monkeypatch.setattr(project_service, "get_settings", lambda: owned[-1])
    status = project_service._extract_and_store_platform(owned[1], "content_1", "youtube", URL)
    assert status == "partial"  # The synthetic eight-second track covers only part of the video.
    receipt = db_session.get(ExtractionReceipt, (owned[3].id, "content_1"))
    raw = db_session.get(MetadataSnapshot, receipt.snapshot_id).raw_payload
    assert raw["views"] == 1234 and raw["likes"] is None and raw["comments"] is None
    assert raw["transcript_available"] == (caption_status == 200)
    assert calls == ["/v1/metadata", "/v1/transcript"]
    operations = db_session.scalars(select(ProviderOperation)).all()
    assert [row.state for row in operations] == ["completed", "completed" if caption_status == 200 else "unavailable"]


@pytest.fixture
def official_config(owned, monkeypatch):
    from types import SimpleNamespace

    config = owned[-1]
    config.youtube_metadata_enrichment_enabled = True
    config.youtube_api_key = "synthetic-key"
    config.redis_url = "redis://synthetic"
    config.youtube_enrichment_daily_units = 100
    monkeypatch.setattr(official, "database_session", storage.database_session)
    monkeypatch.setattr(official, "enforce_rate", lambda *_: None)
    monkeypatch.setattr(official, "client", lambda *_: SimpleNamespace(eval=lambda *_: 1))
    monkeypatch.setattr(project_service, "get_settings", lambda: config)
    return config


@pytest.mark.parametrize("channel_status", [200, 403])
def test_official_preflight_supports_native_transcript_and_fresh_cache(
    db_session, owned, local_boundaries, monkeypatch, official_config, channel_status,
):
    config = official_config
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/videos"):
            assert "contentDetails" in request.url.params["part"]
            return httpx.Response(200, json={"items": [{
                "id": "bounded_one", "status": {"privacyStatus": "public"},
                "contentDetails": {"duration": "PT30S"},
                "snippet": {"title": "Official synthetic video", "liveBroadcastContent": "none", "channelId": "channel"},
                "statistics": {"viewCount": "1000"},
            }]})
        if request.url.path.endswith("/channels"):
            return httpx.Response(channel_status, json={"items": [
                {"id": "channel", "statistics": {"subscriberCount": "123"}},
            ]})
        assert request.url.path.endswith("/transcript")
        return httpx.Response(200, json={"lang": "en", "content": [
            {"text": "Official metadata with native captions.", "offset": 0, "duration": 8000},
        ]})

    fake_transport(monkeypatch, respond)
    assert project_service._extract_and_store_platform(owned[1], "content_1", "youtube", URL) == "partial"
    operation, = db_session.scalars(select(ProviderOperation)).all()
    assert operation.kind == "extraction" and operation.state == "completed"
    assert operation.provider_details["metadata_preflight_snapshot_id"]
    receipt = db_session.get(ExtractionReceipt, (owned[3].id, "content_1"))
    raw = db_session.get(MetadataSnapshot, receipt.snapshot_id).raw_payload
    assert raw[cache.METADATA_CAPTURE]["provenance"]["provider"] == "youtube_data_api"
    assert raw["transcript_evidence"]["provenance"]["provider"] == "supadata"
    assert raw["likes"] is None and raw["duration_seconds"] == 30
    assert raw["subscriber_count"] == (123 if channel_status == 200 else None)
    cached = cache.plan(db_session, URL, "youtube", config).complete
    assert cached is not None and cached.metadata.views == 1000
    assert cached.metadata._capture["captured_at"] == raw[cache.METADATA_CAPTURE]["captured_at"]
    assert calls == ["/youtube/v3/videos", "/youtube/v3/channels", "/v1/transcript"]


def test_failed_official_request_falls_back_without_duplicate_enrichment(
    db_session, owned, local_boundaries, monkeypatch, official_config,
):
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/videos"):
            raise httpx.ReadTimeout("synthetic-official-timeout")
        if request.url.path.endswith("/metadata"):
            return httpx.Response(200, json=metadata())
        return httpx.Response(404)

    fake_transport(monkeypatch, respond)
    assert project_service._extract_and_store_platform(owned[1], "content_1", "youtube", URL) == "partial"
    assert calls == ["/youtube/v3/videos", "/v1/metadata", "/v1/transcript"]
    assert len(db_session.scalars(select(ProviderOperation)).all()) == 2


@pytest.mark.parametrize("captions", [True, False])
def test_optional_counts_need_no_fabrication_and_insufficient_evidence_fails_promptly(
    db_session, unclaimed, local_boundaries, monkeypatch, captions,
):
    from app.db.models.account import UserEntitlement, UsageEvent
    from app.workers import ingestion_tasks, job_runtime

    owner, project, reservation, job, config = unclaimed
    monkeypatch.setattr(project_service, "get_settings", lambda: config)
    monkeypatch.setattr(ingestion_tasks, "extract_project_videos",
                        lambda identifier: project_service._extract_and_store_platform(identifier, "content_1", "youtube", URL))
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/metadata"):
            payload = metadata()
            payload["stats"] = {}
            return httpx.Response(200, json=payload)
        return httpx.Response(200 if captions else 404, json={"lang": "en", "content": [
            {"text": "A supported source explanation.", "offset": 0, "duration": 8000},
        ]})

    fake_transport(monkeypatch, respond)
    if captions:
        # Keep this check at the extraction boundary; this fixture has one source.
        from app.services import execution_authority as authority
        with authority.execution_scope(authority.claim_phase(db_session, job, reservation, "extraction", config, job.id)):
            assert project_service._extract_and_store_platform(project, "content_1", "youtube", URL) == "partial"
        assert db_session.get(ExtractionReceipt, (job.id, "content_1")) is not None
    else:
        with pytest.raises(job_runtime.WorkerTaskFailedError):
            ingestion_tasks.ingest_project_task.run(job.id)
        assert job.status == "FAILED" and job.error_code == "INSUFFICIENT_SOURCE_EVIDENCE"
        assert reservation.state == "failed"
        entitlement = db_session.get(UserEntitlement, owner.user_id)
        assert (entitlement.reserved, entitlement.consumed) == (0, 0)
        assert db_session.get(ExtractionReceipt, (job.id, "content_1")) is None
        assert len(db_session.scalars(select(UsageEvent).where(
            UsageEvent.reference_id == reservation.id, UsageEvent.kind == "analysis_failed",
        )).all()) == 1
    saved = storage.get_video_by_project_slot(project, "content_1")
    assert saved["views"] is None
    assert calls == ["/v1/metadata", "/v1/transcript"]


@pytest.mark.parametrize("phase", ["metadata", "transcript"])
def test_worker_timeout_closes_execution_state_and_preserves_unknown_exposure(
    db_session, unclaimed, local_boundaries, monkeypatch, phase,
):
    from app.db.models.account import BudgetAccount, UserEntitlement
    from app.db.models.project import Project
    from app.workers import ingestion_tasks, job_runtime

    owner, project, reservation, job, config = unclaimed
    monkeypatch.setattr(project_service, "get_settings", lambda: config)
    monkeypatch.setattr(ingestion_tasks, "extract_project_videos",
                        lambda identifier: project_service._extract_and_store_platform(identifier, "content_1", "youtube", URL))

    def respond(request):
        if request.url.path.endswith("/" + phase):
            raise httpx.ReadTimeout("synthetic-private-provider-error")
        return httpx.Response(200, json=metadata())

    fake_transport(monkeypatch, respond)
    with pytest.raises(job_runtime.WorkerTaskFailedError):
        ingestion_tasks.ingest_project_task.run(job.id)
    assert job.status == "FAILED" and job.error_code == "PROVIDER_TIMEOUT"
    assert job.lease_expires_at is None and job.index_publication_digest is None
    assert db_session.get(Project, project).status == "failed"
    assert reservation.state == "needs_reconciliation"
    assert db_session.get(UserEntitlement, owner.user_id).reserved == 1
    operations = db_session.scalars(select(ProviderOperation)).all()
    assert len(operations) == (1 if phase == "metadata" else 2)
    assert operations[-1].state == "needs_reconciliation"
    assert all(row.provider_details["actual_billed_cost_usd"] is None for row in operations)
    assert db_session.get(BudgetAccount, "global").reserved_usd == sum(row.ceiling_usd for row in operations)
    assert db_session.get(ExtractionReceipt, (job.id, "content_1")) is None

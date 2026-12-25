from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api import ingestion
from app.core.access import current_principal
from app.core.http_errors import http_error
from app.db.models.account import AnalysisReservation, BudgetAccount, DispatchOutbox, ProviderOperation, UsageEvent
from app.db.models.content_item import ContentItem
from app.db.models.extraction_receipt import ExtractionReceipt
from app.db.models.ingestion_job import IngestionJob
from app.db.models.metadata_snapshot import MetadataSnapshot
from app.db.models.project import Project
from app.db.repositories import storage_repository as storage
from app.db.repositories.job_repository import JobRepository
from app.db.repositories.project_repository import ProjectRepository
from app.extraction import accounting, bounded_provider, policy
from app.models.video import TranscriptSegment, VideoExtractionResult, VideoMetadata
from app.services import admitted_ingestion, execution_authority as authority, ingestion_service, project_service
from app.services.account_usage import balance, reserve, settle
from app.services.evidence_quality import validate_extraction
from app.workers import dispatch_outbox, ingestion_tasks, job_runtime, owned_execution
from tests.unit.test_account_entitlements import account
from tests.unit.test_bounded_extraction import OTHER, URL, settings


KEY = "historical-source-admission"
ALIAS = "https://youtu.be/bounded_one?t=8"


@contextmanager
def owner_scope(owner):
    token = current_principal.set(owner)
    try:
        yield
    finally:
        current_principal.reset(token)


def draft(session, owner, first=URL, second=OTHER):
    with owner_scope(owner):
        return ProjectRepository(session).create(
            project_id=str(uuid4()), content_1_url=first, content_2_url=second,
            content_1_platform="youtube", content_2_platform="youtube", status="created",
        )["project_id"]


def historical_operation(session, owner, config, *, slot="content_1", cache=None, verified=True, uncertain=False):
    project_id = draft(session, owner)
    url = URL if slot == "content_1" else OTHER
    with owner_scope(owner):
        reservation, _ = reserve(session, owner, project_id, str(uuid4()))
        job = JobRepository(session).create(project_id)
        authority.initialize_deadlines(session, job, config)
        reservation.job_id = job.id
        session.add(DispatchOutbox(id=job.id, reservation_id=reservation.id, argument=job.id,
                                   task_name="creatorlens.ingest_project"))
        session.flush()
        claim = authority.claim_phase(session, job, reservation, "extraction", config, job.id)
        with authority.execution_scope(claim):
            operation = accounting.admit(session, owner, project_id, slot, url, "youtube", "metadata",
                                         settings=config, rate=False)
            accounting.claim(session, operation, owner)
            if uncertain:
                assert accounting.finish(session, operation, "needs_reconciliation")
            else:
                assert accounting.finish(session, operation, "completed", response_status=200, verified_duration=30)
            if cache is not None:
                result = validate_extraction(VideoExtractionResult(metadata=VideoMetadata(
                    platform="youtube", slot=slot, url=url, title="Public evidence", duration_seconds=30,
                    extraction_status="ready", transcript_source="supadata_platform_captions",
                    transcript_evidence={
                        "extracted_at": (datetime.now(UTC) - timedelta(days=2 if cache == "expired" else 0)).isoformat(),
                        "provenance": {"extraction_policy": "unknown-policy" if cache == "incompatible" else policy.POLICY_VERSION},
                    },
                ), transcript_segments=[TranscriptSegment(segment_index=0, start_time=0, end_time=4,
                                                          text="This synthetic source discusses creative pacing.")]))
                content_hash, metadata_hash, transcript_hash = project_service._cache_hashes(result)
                item_id, _ = storage.persist_extraction_slot(project_id, slot, result, normalized_url=url,
                    content_hash=content_hash, metadata_hash=metadata_hash, transcript_hash=transcript_hash,
                    reused_cache=False)
                if cache == "invalid":
                    session.get(ContentItem, item_id).content_hash = "0" * 64
                if cache == "malformed":
                    receipt = session.get(ExtractionReceipt, (job.id, slot))
                    snapshot = session.get(MetadataSnapshot, receipt.snapshot_id)
                    snapshot.raw_payload = dict(snapshot.raw_payload, transcript_evidence="invalid-structure")
            else:
                item_id = None
        assert authority.invalidate_execution(session, claim)
        settle(session, reservation.id, "needs_reconciliation")
        if not verified:
            row = session.get(ProviderOperation, operation)
            row.provider_details = dict(row.provider_details, execution_generation=None)
            session.flush()
    return operation, item_id


@pytest.fixture
def admission(db_session, monkeypatch):
    @contextmanager
    def database():
        with db_session.begin_nested():
            yield db_session

    config = settings(evidence_cache_max_age_seconds=86400)
    for module in (accounting, admitted_ingestion, bounded_provider, ingestion_service, job_runtime,
                   owned_execution, project_service, storage):
        if hasattr(module, "database_session"):
            monkeypatch.setattr(module, "database_session", database)
        if hasattr(module, "get_settings"):
            monkeypatch.setattr(module, "get_settings", lambda: config)
    for name in ("get_cached_extraction", "get_project_record", "update_project_status", "update_content_cache_observation"):
        monkeypatch.setattr(project_service, name, getattr(storage, name))
    monkeypatch.setattr(admitted_ingestion, "enforce_rate", lambda *_: None)
    monkeypatch.setattr(accounting, "enforce_rate", lambda *_: None)
    monkeypatch.setattr(bounded_provider, "enforce_provider_rate", lambda *_: None)
    maintenance, publications = [], []
    monkeypatch.setattr(admitted_ingestion, "maintain_owner", lambda **kwargs: maintenance.append(kwargs))
    monkeypatch.setattr(dispatch_outbox, "dispatch", lambda **kwargs: publications.append(kwargs) or 1)

    api = FastAPI()
    api.include_router(ingestion.router)

    @api.exception_handler(HTTPException)
    async def structured_error(_request, exc):
        return http_error(exc)

    with TestClient(api) as client:
        monkeypatch.setattr(bounded_provider.httpx, "Client", lambda **_: pytest.fail("Unexpected provider transport"))
        yield client, config, maintenance, publications


def submit(client, owner, project_id, key=KEY):
    with owner_scope(owner):
        return client.post(f"/api/projects/{project_id}/ingest", headers={"Idempotency-Key": key})


def project_rows(session, model, project_id):
    return session.scalars(select(model).where(model.project_id == project_id)).all()


def budget_totals(session):
    return dict(session.execute(select(BudgetAccount.id, BudgetAccount.reserved_usd)).all())


def assert_early_rejection(session, owner, project_id, response, previous_credits, previous_budgets):
    assert response.status_code == 409 and response.json()["code"] == "HISTORICAL_EXTRACTION_REVIEW"
    assert "Previous extraction" in response.json()["detail"]
    for model in (AnalysisReservation, IngestionJob, ProviderOperation):
        assert project_rows(session, model, project_id) == []
    assert session.scalars(select(DispatchOutbox).where(DispatchOutbox.argument.in_(
        select(IngestionJob.id).where(IngestionJob.project_id == project_id),
    ))).all() == []
    assert budget_totals(session) == previous_budgets
    assert balance(session, owner.user_id) == previous_credits
    assert session.get(Project, project_id).status == "created"


@pytest.mark.parametrize(("slot", "url"), [("content_1", URL), ("content_1", ALIAS), ("content_2", URL)])
def test_historical_source_rejected_before_execution_or_accounting(db_session, admission, slot, url):
    client, config, maintenance, publications = admission
    owner = account(db_session)
    historical_id, _ = historical_operation(db_session, owner, config, slot=slot, verified=False)
    project_id = draft(db_session, owner, first=url)
    credits, budgets = balance(db_session, owner.user_id), budget_totals(db_session)
    outboxes = db_session.scalars(select(DispatchOutbox.id)).all()
    response = submit(client, owner, project_id)
    assert_early_rejection(db_session, owner, project_id, response, credits, budgets)
    assert historical_id not in response.text and owner.user_id not in response.text
    assert maintenance == publications == []
    assert db_session.scalars(select(DispatchOutbox.id)).all() == outboxes


def test_historical_restriction_and_cached_evidence_are_owner_scoped(db_session, admission):
    client, config, maintenance, publications = admission
    blocked_owner, other_owner = account(db_session), account(db_session)
    historical_operation(db_session, blocked_owner, config, verified=False)
    historical_operation(db_session, other_owner, config, cache="valid")
    blocked = draft(db_session, blocked_owner, first=ALIAS)
    response = submit(client, blocked_owner, blocked)
    assert response.status_code == 409 and response.json()["code"] == "HISTORICAL_EXTRACTION_REVIEW"
    assert submit(client, other_owner, blocked).status_code == 404
    new_owner = account(db_session)
    allowed = draft(db_session, new_owner, first=ALIAS)
    response = submit(client, new_owner, allowed)
    assert response.status_code == 202
    assert balance(db_session, blocked_owner.user_id)["reserved"] == 1
    assert balance(db_session, new_owner.user_id)["reserved"] == 1
    assert maintenance == [{"admission": True}] and publications == [{"only_id": response.json()["job_id"]}]


@pytest.mark.parametrize("cache", ["valid", "invalid", "malformed", "expired", "incompatible"])
def test_only_compatible_usable_cache_allows_admission(db_session, admission, cache):
    client, config, maintenance, publications = admission
    owner = account(db_session)
    _, item_id = historical_operation(db_session, owner, config, cache=cache, verified=False)
    project_id = draft(db_session, owner, first=ALIAS)
    prior_credits, prior_budgets = balance(db_session, owner.user_id), budget_totals(db_session)
    receipt_keys = db_session.execute(select(ExtractionReceipt.job_id, ExtractionReceipt.slot)).all()
    item = db_session.get(ContentItem, item_id)
    cache_identity = item.content_hash, item.updated_at
    response = submit(client, owner, project_id)
    assert db_session.execute(select(ExtractionReceipt.job_id, ExtractionReceipt.slot)).all() == receipt_keys
    assert (item.content_hash, item.updated_at) == cache_identity
    if cache != "valid":
        assert_early_rejection(db_session, owner, project_id, response, prior_credits, prior_budgets)
        assert maintenance == publications == []
        return

    assert response.status_code == 202
    job_id = response.json()["job_id"]
    with owner_scope(owner):
        job = db_session.get(IngestionJob, job_id)
        reservation, = project_rows(db_session, AnalysisReservation, project_id)
        claim = authority.claim_phase(db_session, job, reservation, "extraction", config, job_id)
        with authority.execution_scope(claim):
            status = project_service._extract_and_store_platform(project_id, "content_1", "youtube", ALIAS)
    assert status in {"ready", "partial"} and db_session.get(ExtractionReceipt, (job_id, "content_1")).reused_cache
    assert project_rows(db_session, ProviderOperation, project_id) == []
    assert budget_totals(db_session) == prior_budgets


def test_cache_invalidated_after_admission_recovers_key_and_worker_releases_once(db_session, admission):
    client, config, maintenance, publications = admission
    owner = account(db_session)
    _, item_id = historical_operation(db_session, owner, config, cache="valid", verified=False)
    project_id = draft(db_session, owner, first=ALIAS)
    prior_credits = balance(db_session, owner.user_id)
    admitted = submit(client, owner, project_id)
    assert admitted.status_code == 202
    job_id = admitted.json()["job_id"]
    db_session.get(ContentItem, item_id).content_hash = "0" * 64
    db_session.flush()
    replay = submit(client, owner, project_id)
    assert replay.status_code == 202 and replay.json()["job_id"] == job_id
    config.provider_emergency_stop = True
    paused_replay = submit(client, owner, project_id)
    assert paused_replay.status_code == 202 and paused_replay.json()["job_id"] == job_id
    config.provider_emergency_stop = False
    same_key_other_draft = submit(client, owner, draft(db_session, owner))
    assert same_key_other_draft.status_code == 409 and same_key_other_draft.json()["code"] == "OPERATION_CONFLICT"
    assert maintenance == [{"admission": True}] and publications == [{"only_id": job_id}] * 2
    with pytest.raises(job_runtime.WorkerTaskFailedError, match="Analysis credit released"):
        ingestion_tasks.ingest_project_task.run(job_id)
    assert ingestion_tasks.ingest_project_task.run(job_id) == {"status": "FAILED"}
    assert submit(client, owner, project_id).json()["status"] == "FAILED"
    job = db_session.get(IngestionJob, job_id)
    reservation, = project_rows(db_session, AnalysisReservation, project_id)
    assert (job.status, job.error_code, reservation.state) == ("FAILED", "HISTORICAL_EXTRACTION_REVIEW", "failed")
    assert balance(db_session, owner.user_id) == prior_credits
    assert project_rows(db_session, ProviderOperation, project_id) == []
    assert db_session.scalars(select(UsageEvent.kind).where(
        UsageEvent.event_key == f"analysis_failed:{reservation.id}",
    )).all() == ["analysis_failed"]


def test_cache_invalidated_before_reservation_is_rechecked(db_session, admission, monkeypatch):
    client, config, maintenance, publications = admission
    owner = account(db_session)
    _, item_id = historical_operation(db_session, owner, config, cache="valid", verified=False)
    project_id = draft(db_session, owner, first=ALIAS)
    credits, budgets = balance(db_session, owner.user_id), budget_totals(db_session)

    def invalidate(**kwargs):
        maintenance.append(kwargs)
        db_session.get(ContentItem, item_id).content_hash = "0" * 64
        db_session.flush()

    monkeypatch.setattr(admitted_ingestion, "maintain_owner", invalidate)
    response = submit(client, owner, project_id)
    assert_early_rejection(db_session, owner, project_id, response, credits, budgets)
    assert maintenance == [{"admission": True}] and publications == []

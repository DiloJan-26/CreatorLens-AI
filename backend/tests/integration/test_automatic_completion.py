"""Atomic post-index completion with isolated SQL; providers are never invoked."""
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4
import pytest
from fastapi import HTTPException
from sqlalchemy import select, func, update
from app.core.access import current_principal
from app.db.models.account import AnalysisReservation, DispatchOutbox, ProviderOperation, UsageEvent
from app.db.models.project import Project
from app.db.repositories.job_repository import JobRepository
from app.db.repositories.content_item_repository import ContentItemRepository
from app.db.repositories.metadata_repository import MetadataRepository
from app.extraction.policy import ExtractionSafetyError
from app.models.video import VideoMetadata
from app.schemas.ingestion import IngestionJobStatus
from app.services import account_usage, provider_admission
from app.services.usage_reconciliation import mark_uncertain_operations
from app.workers import job_runtime
from tests.unit.test_account_entitlements import account, project


@pytest.fixture
def indexed(db_session, monkeypatch):
    principal=account(db_session); pid=project(db_session,principal)
    reservation,_=account_usage.reserve(db_session,principal,pid,"auto-completion")
    job=JobRepository(db_session).create(pid);reservation.job_id=job.id
    job.status="INDEXING";db_session.get(Project,pid).status="indexing"
    for slot in ("content_1","content_2"):
        item=ContentItemRepository(db_session).upsert(project_id=pid,slot=slot,platform="youtube",url="https://youtu.be/"+slot,extraction_status="partial",transcript_available=False,transcript_segment_count=0)
        MetadataRepository(db_session).create_snapshot(content_item=item,metadata=VideoMetadata(platform="youtube",slot=slot,url=item.url,views=1000,extraction_status="partial"))
    db_session.flush()
    @contextmanager
    def database():
        with db_session.begin_nested():yield db_session
    monkeypatch.setattr(job_runtime,"database_session",database)
    handle=current_principal.set(principal)
    try:yield principal,pid,reservation,job
    finally:current_principal.reset(handle)


@pytest.mark.parametrize("target",[IngestionJobStatus.READY,IngestionJobStatus.PARTIAL_READY])
def test_index_completion_settles_once_and_opens_assistant_admission(db_session,monkeypatch,indexed,target):
    principal,pid,reservation,job=indexed
    monkeypatch.setattr(provider_admission,"paid_configuration",lambda *a:Decimal(".01"))
    job_runtime.complete_indexed_job(job.id,pid,target)
    assert job.status==target.value and db_session.get(Project,pid).status==target.value.lower()
    assert reservation.state=="completed" and reservation.completion_mode=="deterministic"
    expected=dict(granted=5,completed=1,reserved=0,available=4)
    assert account_usage.balance(db_session,principal.user_id)==expected
    job_runtime.complete_indexed_job(job.id,pid,target)
    account_usage.complete_owned_analysis(db_session,principal,pid,False)
    assert account_usage.balance(db_session,principal.user_id)==expected
    assert db_session.scalar(select(func.count()).select_from(UsageEvent).where(UsageEvent.reference_id==reservation.id,UsageEvent.kind=="analysis_completed"))==1
    assert not db_session.scalar(select(ProviderOperation.id).where(ProviderOperation.project_id==pid))
    # Admission only: no model request; existing limits and quota remain authoritative.
    settings=SimpleNamespace(user_budget_usd="1",global_budget_usd="2",assistant_admissions_per_analysis=3,llm_provider="gemini",llm_model="gemini-3.5-flash-lite",llm_estimate_service_tier="standard")
    identifier=provider_admission.admit(db_session,principal,pid,"assistant",settings=settings,rate=False)
    assert db_session.get(ProviderOperation,identifier).kind=="assistant"
    next_pid=project(db_session,principal)
    account_usage.reserve(db_session,principal,next_pid,"next-analysis")
    assert account_usage.balance(db_session,principal.user_id)["reserved"]==1


@pytest.mark.parametrize("state",["admitted","running","needs_reconciliation"])
def test_unsettled_provider_work_rolls_back_all_completion_state(db_session,indexed,state):
    principal,pid,reservation,job=indexed
    db_session.add(ProviderOperation(id=str(uuid4()),reservation_id=reservation.id,project_id=pid,user_id=principal.user_id,kind="extraction",slot="content_2",attempt=1,state=state,ceiling_usd=Decimal(".05")))
    db_session.flush()
    with pytest.raises(HTTPException):job_runtime.complete_indexed_job(job.id,pid,IngestionJobStatus.PARTIAL_READY)
    assert job.status=="INDEXING" and db_session.get(Project,pid).status=="indexing"
    assert reservation.state=="reserved" and account_usage.balance(db_session,principal.user_id)["completed"]==0
    assert not db_session.scalar(select(UsageEvent.id).where(UsageEvent.reference_id==reservation.id,UsageEvent.kind=="analysis_completed"))


@pytest.mark.parametrize("state",["failed","cancelled","needs_reconciliation"])
def test_closed_or_unresolved_analysis_cannot_auto_complete(db_session,indexed,state):
    principal,pid,reservation,job=indexed;reservation.state=state;db_session.flush()
    with pytest.raises(HTTPException):job_runtime.complete_indexed_job(job.id,pid,IngestionJobStatus.PARTIAL_READY)
    with pytest.raises(HTTPException):account_usage.complete_owned_analysis(db_session,principal,pid,False)
    assert job.status=="INDEXING" and account_usage.balance(db_session,principal.user_id)["completed"]==0


@pytest.mark.parametrize("damage",["missing_content","empty_metrics","failed_job","stale_job","wrong_owner"])
def test_completion_requires_current_owned_job_and_usable_evidence(db_session,indexed,damage):
    principal,pid,reservation,job=indexed
    if damage=="missing_content":
        item=ContentItemRepository(db_session).get_model_by_slot(pid,"content_2");db_session.delete(item)
    elif damage=="empty_metrics":
        item=ContentItemRepository(db_session).get_model_by_slot(pid,"content_2")
        MetadataRepository(db_session).create_snapshot(content_item=item,metadata=VideoMetadata(platform="youtube",slot="content_2",url=item.url,extraction_status="partial"))
    elif damage=="failed_job":job.status="FAILED"
    elif damage=="stale_job":reservation.job_id="other-job"
    else:db_session.get(Project,pid).owner_user_id=account(db_session).user_id
    db_session.flush()
    before_job=job.status
    with pytest.raises((HTTPException,ValueError)):job_runtime.complete_indexed_job(job.id,pid,IngestionJobStatus.PARTIAL_READY)
    assert job.status==before_job and account_usage.balance(db_session,principal.user_id)["completed"]==0


def _known_worker_failure(job_id, project_id):
    return job_runtime.retry_or_fail_job(
        SimpleNamespace(), job_id=job_id, project_id=project_id,
        exc=ExtractionSafetyError("Synthetic extraction failure."),
        error_code="INGESTION_FAILED", fallback_message="Extraction failed.",
    )


@pytest.mark.parametrize("target", [IngestionJobStatus.READY, IngestionJobStatus.PARTIAL_READY])
def test_late_failure_and_duplicate_success_leave_newer_analysis_intact(db_session, indexed, target, caplog):
    principal, pid, reservation, job = indexed
    job_runtime.complete_indexed_job(job.id, pid, target)
    terminal = JobRepository.to_record(job)
    newer, _ = account_usage.reserve(db_session, principal, pid, "newer-analysis")
    newer.job_id = JobRepository(db_session).create(pid).id
    project_record = db_session.get(Project, pid)
    project_record.status = "extracting"
    db_session.flush()
    project_updated_at = project_record.updated_at

    assert _known_worker_failure(job.id, pid) == target
    job_runtime.complete_indexed_job(job.id, pid, target)
    db_session.expire_all()
    assert JobRepository.to_record(job) == terminal
    assert project_record.status == "extracting" and project_record.updated_at == project_updated_at
    assert reservation.state == "completed" and newer.state == "reserved"
    assert account_usage.balance(db_session, principal.user_id) == dict(
        granted=5, completed=1, reserved=1, available=3,
    )
    assert any(record.failure.code == "TERMINAL_JOB_CONFLICT" for record in caplog.records if hasattr(record, "failure"))


def test_matching_worker_failure_settles_once_and_blocks_late_success(db_session, indexed):
    principal, pid, reservation, job = indexed
    with pytest.raises(job_runtime.WorkerTaskFailedError, match="analysis credit released"):
        _known_worker_failure(job.id, pid)
    terminal = JobRepository.to_record(job)
    assert _known_worker_failure(job.id, pid) == IngestionJobStatus.FAILED
    with pytest.raises(HTTPException, match="different terminal result"):
        job_runtime.complete_indexed_job(job.id, pid, IngestionJobStatus.PARTIAL_READY)
    assert terminal == JobRepository.to_record(job)
    assert reservation.state == "failed" and db_session.get(Project, pid).status == "failed"
    assert account_usage.balance(db_session, principal.user_id)["available"] == 5
    assert db_session.scalar(select(func.count()).select_from(UsageEvent).where(
        UsageEvent.kind == "analysis_failed", UsageEvent.reference_id == reservation.id,
    )) == 1


@pytest.mark.parametrize("mismatch", ["missing", "project", "owner", "outbox"])
def test_unmatched_terminal_writes_leave_job_project_and_credits_intact(db_session, indexed, mismatch):
    principal, pid, reservation, job = indexed
    requested_project = pid
    actor = principal
    if mismatch == "missing":
        reservation.job_id = None
    elif mismatch == "project":
        requested_project = project(db_session, principal)
    elif mismatch == "owner":
        actor = account(db_session)
    else:
        other_owner = account(db_session)
        other, _ = account_usage.reserve(db_session, other_owner, project(db_session, other_owner), "other-outbox")
        db_session.add(DispatchOutbox(id=job.id, reservation_id=other.id,
                                     task_name="creatorlens.ingest_project", argument=job.id))
    db_session.flush()
    before = JobRepository.to_record(job), account_usage.balance(db_session, principal.user_id)
    token = current_principal.set(actor)
    try:
        with pytest.raises(job_runtime.WorkerTaskFailedError):
            _known_worker_failure(job.id, requested_project)
        with pytest.raises(HTTPException) as error:
            job_runtime.complete_indexed_job(job.id, requested_project, IngestionJobStatus.PARTIAL_READY)
        assert error.value.status_code == (404 if mismatch == "owner" else 409)
    finally:
        current_principal.reset(token)

    assert before == (JobRepository.to_record(job), account_usage.balance(db_session, principal.user_id))
    assert reservation.state == "reserved" and db_session.get(Project, pid).status == "indexing"
    if mismatch == "outbox":
        assert other.state == "reserved"


def test_closed_old_reservation_cannot_be_substituted_with_newer_active_one(db_session, indexed):
    principal, pid, reservation, job = indexed
    account_usage.settle(db_session, reservation.id, "failed", verified_no_active_work=True)
    newer, _ = account_usage.reserve(db_session, principal, pid, "newer-active")

    with pytest.raises(job_runtime.WorkerTaskFailedError):
        _known_worker_failure(job.id, pid)
    with pytest.raises(HTTPException):
        job_runtime.complete_indexed_job(job.id, pid, IngestionJobStatus.READY)
    assert job.status == "INDEXING" and db_session.get(Project, pid).status == "indexing"
    assert reservation.state == "failed" and newer.state == "reserved"
    assert account_usage.balance(db_session, principal.user_id)["reserved"] == 1


def test_api_completion_refreshes_job_link_before_using_legacy_path(db_session, indexed):
    principal, pid, reservation, job = indexed
    reservation.job_id = None
    db_session.get(Project, pid).status = "ready"
    db_session.flush()
    db_session.execute(update(AnalysisReservation).where(AnalysisReservation.id == reservation.id)
                       .values(job_id=job.id).execution_options(synchronize_session=False))
    assert reservation.job_id is None

    with pytest.raises(HTTPException, match="Wait for the admitted ingestion job"):
        account_usage.complete_owned_analysis(db_session, principal, pid, False)
    assert reservation.job_id == job.id and reservation.state == "reserved"
    assert account_usage.balance(db_session, principal.user_id)["completed"] == 0


@pytest.mark.parametrize("finish_first", [False, True])
def test_reconciliation_respects_terminal_winner(db_session, indexed, finish_first):
    principal, pid, reservation, job = indexed
    reservation.state = "processing"
    db_session.add(DispatchOutbox(id=job.id, reservation_id=reservation.id,
                                 task_name="creatorlens.ingest_project", argument=job.id, state="claimed"))
    account_usage.event(db_session, principal.user_id, "ingestion_claimed", job.id)
    db_session.flush()
    review_time = datetime.now(UTC) + timedelta(hours=1)
    target = IngestionJobStatus.PARTIAL_READY
    if finish_first:
        job_runtime.complete_indexed_job(job.id, pid, target)
        terminal = JobRepository.to_record(job)
        mark_uncertain_operations(db_session, now=review_time)
        assert terminal == JobRepository.to_record(job)
        assert reservation.state == "completed" and db_session.get(Project, pid).status == "partial_ready"
        assert account_usage.balance(db_session, principal.user_id)["completed"] == 1
    else:
        mark_uncertain_operations(db_session, now=review_time)
        terminal = JobRepository.to_record(job)
        with pytest.raises(HTTPException, match="different terminal result"):
            job_runtime.complete_indexed_job(job.id, pid, target)
        assert terminal == JobRepository.to_record(job)
        assert job.status == "FAILED" and job.error_code == "NEEDS_RECONCILIATION"
        assert reservation.state == "needs_reconciliation" and db_session.get(Project, pid).status == "indexing"
        assert account_usage.balance(db_session, principal.user_id)["reserved"] == 1


@pytest.mark.parametrize("complete", [False, True])
def test_terminal_settlement_write_failure_rolls_back_all_side_effects(db_session, indexed, monkeypatch, caplog, complete):
    principal, pid, reservation, job = indexed
    old = JobRepository.to_record(job)
    balance = account_usage.balance(db_session, principal.user_id)
    def fail_event(session, user_id, kind, reference, details=None):
        raise RuntimeError("synthetic private settlement failure")

    monkeypatch.setattr(account_usage, "event", fail_event)
    if complete:
        with pytest.raises(RuntimeError):
            job_runtime.complete_indexed_job(job.id, pid, IngestionJobStatus.READY)
        records = [record for record in caplog.records if hasattr(record, "failure")]
        assert [record.failure.code for record in records] == ["COMPLETION_RECORDING_FAILED"]
        assert records[0].diagnostic_fields["reservation_id"] == reservation.id
    else:
        with pytest.raises(job_runtime.WorkerTaskFailedError):
            _known_worker_failure(job.id, pid)
        codes = [record.failure.code for record in caplog.records if hasattr(record, "failure")]
        assert codes == ["INGESTION_FAILED", "FAILURE_RECORDING_FAILED"]
    assert "synthetic private settlement failure" not in caplog.text
    db_session.expire_all()
    assert JobRepository.to_record(job) == old
    assert reservation.state == "reserved" and db_session.get(Project, pid).status == "indexing"
    assert account_usage.balance(db_session, principal.user_id) == balance
    assert not db_session.scalar(select(UsageEvent.id).where(
        UsageEvent.kind.in_(["analysis_completed", "analysis_failed"]),
        UsageEvent.reference_id == reservation.id,
    ))

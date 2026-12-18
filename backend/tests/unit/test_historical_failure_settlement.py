from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.core.access import current_principal
from app.core.failures import OperationFailure
from app.db.models.account import BudgetAccount, DispatchOutbox, ProviderOperation, UsageEvent
from app.db.models.project import Project
from app.db.repositories.job_repository import JobRepository
from app.extraction import accounting, bounded_provider
from app.services import execution_authority as authority, maintenance, usage_reconciliation
from app.services.account_usage import balance, reserve, settle
from app.services.operator_access import OperatorDenied
from app.workers import ingestion_tasks, job_runtime, owned_execution
from app.workers.job_runtime import WorkerTaskFailedError
from tests.unit.test_bounded_extraction import OTHER, URL, owned, preflight, unclaimed  # noqa: F401
from tests.unit.test_execution_authority import local_boundaries  # noqa: F401
from tests.unit.test_execution_recovery import recovery_clock  # noqa: F401
from tests.unit.test_maintenance import clock, new_project  # noqa: F401
from tests.unit.test_operator_credit import apply, operator_env, preview, private  # noqa: F401


def historical_denial():
    return accounting.extraction_denial(409, "Historical source requires review.", "HISTORICAL_EXTRACTION_REVIEW")


def record_failure(job, exc):
    return job_runtime.retry_or_fail_job(
        SimpleNamespace(), job_id=job.id, project_id=job.project_id, exc=exc,
        error_code="INGESTION_FAILED", fallback_message="Background ingestion failed.",
    )


def reservation_operations(session, reservation):
    return session.scalars(select(ProviderOperation).where(
        ProviderOperation.reservation_id == reservation.id,
    )).all()


def terminal_events(session, reservation):
    return session.scalars(select(UsageEvent.kind).where(
        UsageEvent.reference_id == reservation.id,
        UsageEvent.kind.in_(("analysis_failed", "analysis_needs_reconciliation", "analysis_completed")),
    )).all()


def monetary_reservations(session, principal):
    return tuple(session.get(BudgetAccount, owner).reserved_usd for owner in (principal.user_id, "global"))


@pytest.mark.parametrize("blocked_slot", ["content_1", "content_2"])
def test_real_worker_settles_only_when_the_entire_reservation_has_no_provider_operations(
    db_session, owned, clock, monkeypatch, blocked_slot,
):
    principal, _, historical_reservation, _, config = owned
    historical_id = preflight(db_session, owned, slot=blocked_slot)
    old_operation = db_session.get(ProviderOperation, historical_id)
    # Modern verified closure is reusable. This denial control requires unverified history.
    old_operation.provider_details = dict(old_operation.provider_details, execution_generation=None)
    old_details = dict(old_operation.provider_details)
    assert authority.invalidate_execution(db_session, authority.current_execution.get())
    settle(db_session, historical_reservation.id, "needs_reconciliation")

    project = new_project(db_session, principal)
    reservation, _ = reserve(db_session, principal, project, str(uuid4()))
    job = JobRepository(db_session).create(project)
    reservation.job_id = job.id
    authority.initialize_deadlines(db_session, job, config)
    db_session.add(DispatchOutbox(id=job.id, reservation_id=reservation.id,
                                  task_name="creatorlens.ingest_project", argument=job.id))
    db_session.flush()
    before_credit = balance(db_session, principal.user_id)
    old_money = monetary_reservations(db_session, principal)
    money_before_denial = []

    def extract(project_id):
        assert project_id == project
        if blocked_slot == "content_2":
            preflight(db_session, (principal, project, reservation, job, config))
        money_before_denial.append(monetary_reservations(db_session, principal))
        bounded_provider.request(project, blocked_slot, URL if blocked_slot == "content_1" else OTHER,
                                 "youtube", "metadata")

    monkeypatch.setattr(owned_execution, "get_settings", lambda: config)
    monkeypatch.setattr(ingestion_tasks, "extract_project_videos", extract)
    monkeypatch.setattr(bounded_provider.httpx, "Client", lambda **_: pytest.fail("Denial reached provider transport"))
    with pytest.raises(WorkerTaskFailedError, match="Previous extraction of this source"):
        ingestion_tasks.ingest_project_task.run(job.id)

    release = blocked_slot == "content_1"
    assert job.status == "FAILED" and job.error_code == "HISTORICAL_EXTRACTION_REVIEW"
    assert job.completed_at is not None and job.lease_expires_at is None
    assert job.execution_generation == (2 if release else 1)
    assert reservation.state == ("failed" if release else "needs_reconciliation")
    assert balance(db_session, principal.user_id) == dict(
        before_credit, reserved=before_credit["reserved"] - release, available=before_credit["available"] + release,
    )
    assert [(row.slot, row.state) for row in reservation_operations(db_session, reservation)] == (
        [] if release else [("content_1", "completed")]
    )
    assert monetary_reservations(db_session, principal) == money_before_denial[0]
    if release:
        assert money_before_denial[0] == old_money
        assert db_session.get(Project, project).status == "failed"
    assert db_session.get(DispatchOutbox, job.id).state == "claimed"
    assert db_session.get(DispatchOutbox, f"index:{job.id}") is None
    assert historical_reservation.state == "needs_reconciliation"
    assert old_operation.state == "completed" and old_operation.provider_details == old_details
    expected_event = "analysis_failed" if release else "analysis_needs_reconciliation"
    assert terminal_events(db_session, reservation) == [expected_event]
    assert ingestion_tasks.ingest_project_task.run(job.id) == {"status": "FAILED"}
    assert terminal_events(db_session, reservation) == [expected_event]
    assert len(money_before_denial) == 1
    assert balance(db_session, principal.user_id)["reserved"] == before_credit["reserved"] - release
    if release:
        assert maintenance.maintain_owner().credits_released == 0
        token = current_principal.set(None)
        try:
            assert maintenance.maintain_shared(trigger="worker_postrun").credits_released == 0
        finally:
            current_principal.reset(token)
        assert terminal_events(db_session, reservation) == [expected_event]


@pytest.mark.parametrize("facts", [
    {"dispatch": None}, {"dispatch": "unknown"}, {"response_received": None}, {"response_received": True},
    {"outcome": "uncertain"}, {"reconciliation": True}, {"stage": "provider_response"},
    {"code": "EXTRACTION_CONCURRENCY_LIMIT"}, None,
])
def test_conflicting_or_missing_evidence_keeps_the_hold(db_session, owned, local_boundaries, facts):
    principal, _, reservation, job, _ = owned
    failure = (HTTPException(409, "Generic conflict") if facts is None
               else OperationFailure(replace(historical_denial().failure, **facts)))
    with pytest.raises(WorkerTaskFailedError, match="Analysis requires review"):
        record_failure(job, failure)
    assert job.status == "FAILED" and reservation.state == "needs_reconciliation"
    assert balance(db_session, principal.user_id)["reserved"] == 1
    assert terminal_events(db_session, reservation) == ["analysis_needs_reconciliation"]


def test_conflicting_index_handoff_keeps_the_hold(db_session, owned, local_boundaries):
    principal, _, reservation, job, _ = owned
    db_session.add(DispatchOutbox(id=f"index:{job.id}", reservation_id=reservation.id,
                                  task_name="creatorlens.index_project", argument=job.id, state="pending"))
    db_session.flush()
    with pytest.raises(WorkerTaskFailedError, match="Analysis requires review"):
        record_failure(job, historical_denial())
    assert job.status == "FAILED" and job.lease_expires_at is None
    assert reservation.state == "needs_reconciliation"
    assert balance(db_session, principal.user_id)["reserved"] == 1
    assert terminal_events(db_session, reservation) == ["analysis_needs_reconciliation"]


@pytest.mark.parametrize("mismatch", ["generation", "reservation_id", "user_id", "project_id", "job_id", "missing"])
def test_unverified_authority_cannot_settle(db_session, owned, local_boundaries, mismatch):
    principal, _, reservation, job, _ = owned
    claim = authority.current_execution.get()
    if mismatch == "generation":
        invalid = replace(claim, generation=claim.generation - 1)
    elif mismatch == "missing":
        invalid = None
    else:
        invalid = replace(claim, **{mismatch: str(uuid4())})
    with authority.execution_scope(invalid), pytest.raises(WorkerTaskFailedError):
        record_failure(job, historical_denial())
    assert job.status == "EXTRACTING_METADATA" and job.execution_generation == claim.generation
    assert job.lease_expires_at is not None and reservation.state == "processing"
    assert balance(db_session, principal.user_id)["reserved"] == 1
    assert terminal_events(db_session, reservation) == []


@pytest.mark.parametrize("failure_mode", ["legacy_hold", "settlement_write"])
def test_owner_maintenance_recovers_old_holds_and_rolled_back_terminal_writes_once(
    db_session, owned, clock, monkeypatch, failure_mode,
):
    principal, project, reservation, job, _ = owned
    original_money = monetary_reservations(db_session, principal)
    if failure_mode == "legacy_hold":
        with pytest.raises(WorkerTaskFailedError, match="Analysis requires review"):
            record_failure(job, OperationFailure(replace(historical_denial().failure, dispatch=None)))
        assert job.status == "FAILED" and reservation.state == "needs_reconciliation"
    else:
        original_settle = job_runtime.settle
        write_error = RuntimeError("Synthetic failure after settlement flush")

        def fail_after_writes(*args, **kwargs):
            row = original_settle(*args, **kwargs)
            assert row.state == "failed" and job.status == "FAILED"
            assert terminal_events(db_session, row) == ["analysis_failed"]
            raise write_error

        with monkeypatch.context() as patch:
            patch.setattr(job_runtime, "settle", fail_after_writes)
            with pytest.raises(WorkerTaskFailedError) as error:
                record_failure(job, historical_denial())
        assert error.value.recording_error is write_error
        assert job.status == "EXTRACTING_METADATA" and reservation.state == "processing"
        assert job.completed_at is None and job.execution_generation == 1
        assert db_session.get(Project, project).status == "created"
        assert terminal_events(db_session, reservation) == []
        clock.now = authority._utc(job.lease_expires_at)

    assert balance(db_session, principal.user_id)["reserved"] == 1
    assert maintenance.maintain_owner().credits_released == 1
    assert job.status == "FAILED" and job.lease_expires_at is None
    assert reservation.state == "failed" and balance(db_session, principal.user_id)["reserved"] == 0
    clock.now += timedelta(seconds=5)
    assert maintenance.maintain_owner().credits_released == 0
    assert usage_reconciliation.reconcile_failed_reservation(
        reservation.id, owner_user_id=principal.user_id,
    ).reason == "already_closed"
    assert terminal_events(db_session, reservation).count("analysis_failed") == 1
    assert monetary_reservations(db_session, principal) == original_money


def test_automatic_settlement_cannot_be_repeated_by_operator(
    db_session, owned, clock, operator_env,
):
    _, _, reservation, job, _ = owned
    with pytest.raises(WorkerTaskFailedError, match="Analysis requires review"):
        record_failure(job, OperationFailure(replace(historical_denial().failure, dispatch=None)))
    with private():
        original = preview(operator_env, reservation)
        assert original["permitted"] and original["expected_credit_delta"] == 1
    assert maintenance.maintain_owner().credits_released == 1
    with private():
        after = preview(operator_env, reservation)
        assert not after["permitted"] and after["reason"] == "reservation_not_held"
        with pytest.raises(OperatorDenied, match="STALE_PREVIEW"):
            apply(operator_env, reservation, original["preview"])
    assert terminal_events(db_session, reservation).count("analysis_failed") == 1

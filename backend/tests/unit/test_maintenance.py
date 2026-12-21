"""Exercise real maintenance decisions with synthetic SQL and a mocked broker."""

from datetime import timedelta
import importlib
import json
import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import event as sqlalchemy_event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.access import current_principal
from app.core.logging import SafeEventFormatter
from app.db import session as database_runtime
from app.db.models.account import BudgetAccount, DispatchOutbox, ProviderOperation, UserEntitlement
from app.db.models.maintenance import MaintenanceClaim
from app.db.repositories.job_repository import JobRepository
from app.db.repositories.project_repository import ProjectRepository
from app.extraction import accounting
from app.services import account_usage, admitted_ingestion, maintenance
from app.services import execution_authority as authority, execution_recovery as execution
from app.services import maintenance_coordination as coordination, usage_reconciliation as financial
from app.workers import dispatch_outbox as relay
from app.workers.celery_app import celery_app
from tests.unit.test_account_entitlements import account
from tests.unit.test_bounded_extraction import OTHER, URL, admit, owned, unclaimed
from tests.unit.test_execution_authority import local_boundaries, move_to_index
from tests.unit.test_execution_recovery import claim_index, recovery_clock


@pytest.fixture
def clock(recovery_clock, monkeypatch):
    for module in (coordination, maintenance, financial, admitted_ingestion):
        monkeypatch.setattr(module, "database_session", execution.database_session)
    for module in (coordination, financial):
        monkeypatch.setattr(module, "database_now", lambda _: recovery_clock.now)
    return recovery_clock


def new_project(session, principal):
    token = current_principal.set(principal)
    try:
        return ProjectRepository(session).create(
            project_id=str(uuid4()), content_1_url=URL, content_2_url=OTHER,
            content_1_platform="youtube", content_2_platform="youtube", status="created",
        )["project_id"]
    finally:
        current_principal.reset(token)


def prepare(session, principal=None):
    principal = principal or account(session)
    project = new_project(session, principal)
    reservation, _ = account_usage.reserve(session, principal, project, str(uuid4()))
    job = JobRepository(session).create(project)
    reservation.job_id = job.id
    authority.initialize_deadlines(session, job, maintenance.get_settings())
    session.add(DispatchOutbox(id=job.id, reservation_id=reservation.id,
                               task_name=relay.TASK_NAMES["extraction"], argument=job.id))
    session.flush()
    return principal, reservation, job


def shared():
    token = current_principal.set(None)
    try:
        return maintenance.maintain_shared(trigger="offline_test")
    finally:
        current_principal.reset(token)


def test_coordination_fences_expiry_and_preserves_shared_cooldown(clock):
    first, status = coordination.acquire("shared")
    assert status == "acquired"
    assert coordination.acquire("shared") == (None, "busy")
    assert coordination.checkpoint(first, "execution", "earlier-job")
    clock.now += timedelta(seconds=coordination.LEASE_SECONDS)
    assert not coordination.active(first)
    assert not coordination.checkpoint(first, "execution", "stale")
    second, status = coordination.acquire("shared")
    assert status == "acquired" and second.replaced_abandoned and second.token != first.token
    assert second.cursors == {"execution": "earlier-job"}
    assert not coordination.finish(first, cooldown_seconds=60)
    assert coordination.active(second)
    assert coordination.finish(second, cooldown_seconds=60)
    assert not coordination.finish(second, cooldown_seconds=60)
    assert coordination.acquire("shared") == (None, "cooldown")
    clock.now += timedelta(seconds=60)
    assert coordination.acquire("shared")[0] is not None


def test_pre_admission_closes_expired_job_and_rechecks_account_under_own_claim(
    db_session, unclaimed, clock, monkeypatch,
):
    principal, project, reservation, job, _ = unclaimed
    unrelated, foreign_hold, foreign_job = prepare(db_session)
    clock.now = max(authority._utc(row.lease_expires_at) for row in (job, foreign_job))
    shared_lease, _ = coordination.acquire("shared")
    assert coordination.finish(shared_lease, cooldown_seconds=60)
    replacement = new_project(db_session, principal)
    monkeypatch.setattr(admitted_ingestion, "paid_configuration", lambda *_: None)
    monkeypatch.setattr(admitted_ingestion, "enforce_rate", lambda *_: None)
    publishes = []
    monkeypatch.setattr(relay, "dispatch", lambda **kwargs: publishes.append(kwargs))
    new = admitted_ingestion.start(replacement, "new-after-recovery")
    assert job.status == "FAILED" and reservation.state == "failed"
    assert foreign_job.status == "PENDING" and foreign_hold.state == "reserved"
    assert coordination.acquire("shared") == (None, "cooldown")
    assert account_usage.balance(db_session, principal.user_id)["reserved"] == 1
    assert publishes == [{"only_id": new.job_id}]
    with pytest.raises(HTTPException) as exc:
        admitted_ingestion.start(new_project(db_session, principal), "limit-still-enforced")
    assert exc.value.status_code == 409
    with pytest.raises(RuntimeError, match="service context"):
        maintenance.maintain_shared(trigger="unauthorized")
    assert execution.recover_job(foreign_job.id, owner_user_id=principal.user_id).action == "review"


def test_verified_ended_incident_releases_credit_and_keeps_unknown_bill(db_session, owned, clock, monkeypatch):
    principal, project, reservation, job, _ = owned
    monkeypatch.setattr("app.extraction.policy.observed_price", lambda *_: None)
    operation = admit(db_session, owned)
    accounting.claim(db_session, operation, principal)
    assert accounting.finish(db_session, operation, "completed", response_status=200, verified_duration=30)
    claim = authority.current_execution.get()
    assert authority.invalidate_execution(db_session, claim)
    job.error_code = "NEEDS_RECONCILIATION"
    reservation.state = "needs_reconciliation"
    ceiling = db_session.get(BudgetAccount, "global").reserved_usd
    monkeypatch.setattr(celery_app, "send_task", lambda *_, **__: pytest.fail("Terminal job must not publish"))
    result = maintenance.maintain_owner()
    assert (result.jobs_examined, result.outbox_attempts, result.credits_released) == (0, 0, 1)
    row = db_session.get(ProviderOperation, operation)
    assert row.state == "completed" and row.provider_details["cost_status"] == "pricing_unavailable"
    assert row.provider_details["actual_billed_cost_usd"] is None
    assert account_usage.balance(db_session, principal.user_id)["available"] == 5
    assert account_usage.execution_counts(account_usage.reservation_executions(
        db_session, principal.user_id, held_only=True))["active_executions"] == 0
    assert job.status == "FAILED" and reservation.state == "failed"
    assert db_session.get(BudgetAccount, "global").reserved_usd == ceiling
    assert account_usage.reserve(db_session, principal, new_project(db_session, principal), "another-valid-job")[1]


def test_shared_maintenance_releases_only_verified_ended_users(db_session, owned, clock):
    cases = []
    for outcome in ("completed", "needs_reconciliation"):
        principal, reservation, job = prepare(db_session)
        handle = current_principal.set(principal)
        try:
            claim = authority.claim_phase(db_session, job, reservation, "extraction", owned[-1], job.id)
            with authority.execution_scope(claim):
                identifier = accounting.admit(db_session, principal, job.project_id, "content_1", URL,
                                              "youtube", "metadata", settings=owned[-1], rate=False)
                accounting.claim(db_session, identifier, principal)
                accounting.finish(db_session, identifier, outcome, response_status=200 if outcome == "completed" else None,
                                  verified_duration=30 if outcome == "completed" else None)
                assert authority.invalidate_execution(db_session, claim)
            reservation.state = "needs_reconciliation"
            cases.append((principal, reservation, identifier))
        finally:
            current_principal.reset(handle)
    money = db_session.get(BudgetAccount, "global").reserved_usd
    result = shared()
    assert result.credits_released == 1
    ended, uncertain = cases
    assert ended[1].state == "failed" and uncertain[1].state == "needs_reconciliation"
    assert account_usage.balance(db_session, ended[0].user_id)["available"] == 5
    assert account_usage.balance(db_session, uncertain[0].user_id)["available"] == 4
    assert db_session.get(ProviderOperation, uncertain[2]).state == "needs_reconciliation"
    assert db_session.get(BudgetAccount, "global").reserved_usd == money
    clock.now += timedelta(seconds=60)
    assert shared().credits_released == 0


@pytest.mark.parametrize("provider_state", ["admitted", "running", None])
def test_provider_and_credit_work_follow_execution_closure(
    db_session, owned, clock, monkeypatch, provider_state,
):
    principal, _, reservation, job, _ = owned
    identifier = None
    if provider_state:
        identifier = admit(db_session, owned)
    if provider_state == "running":
        accounting.claim(db_session, identifier, principal)
        db_session.get(ProviderOperation, identifier).created_at = clock.now - timedelta(hours=1)
    previous = db_session.get(BudgetAccount, "global").reserved_usd
    assert maintenance.maintain_owner().jobs_examined == 0
    assert job.status == "EXTRACTING_METADATA"
    clock.now = authority._utc(job.lease_expires_at)
    result = maintenance.maintain_owner()
    assert (result.jobs_examined, result.jobs_closed, result.outbox_attempts, result.failures) == (1, 1, 0, 0)
    assert result.credits_released == (provider_state != "running")
    assert db_session.get(BudgetAccount, "global").reserved_usd == previous
    if provider_state:
        operation = db_session.get(ProviderOperation, identifier)
        assert operation.state == ("safe_failure" if provider_state == "admitted" else "needs_reconciliation")
    assert reservation.state == ("needs_reconciliation" if provider_state == "running" else "failed")
    clock.now += timedelta(seconds=5)
    assert maintenance.maintain_owner().credits_released == 0


def test_maintenance_requeues_and_publishes_receipt_backed_index(db_session, owned, clock, monkeypatch):
    _, _, reservation, job, _ = owned
    move_to_index(db_session, job, reservation)
    old = claim_index(db_session, owned)
    job.lease_expires_at = clock.now
    calls = []

    def send(task, **kwargs):
        assert clock.transactions == 0
        calls.append((task, kwargs))

    monkeypatch.setattr(celery_app, "send_task", send)
    result = maintenance.maintain_owner()
    assert (result.indexing_recovered, result.outbox_attempts, result.outbox_acknowledged) == (1, 1, 1)
    assert calls[0][1]["headers"] == {relay.MAINTENANCE_DELIVERY_HEADER: True}
    assert calls[0][1]["task_id"] == old.outbox_id
    assert job.status == "CHUNKING" and job.extraction_generation == old.extraction_generation
    assert db_session.get(DispatchOutbox, old.outbox_id).state == "sent"


def test_backlog_wrap_and_item_failure_do_not_starve_other_jobs(db_session, clock, monkeypatch):
    rows = [prepare(db_session) for _ in range(7)]
    expected = sorted((job for _, _, job in rows), key=lambda job: job.id)
    for job in expected:
        job.lease_expires_at = clock.now
    original = execution.recover_job

    def recover(identifier, **kwargs):
        if identifier == expected[0].id:
            raise RuntimeError("synthetic item failure")
        return original(identifier, **kwargs)

    monkeypatch.setattr(execution, "recover_job", recover)
    first = shared()
    assert (first.jobs_examined, first.jobs_closed, first.failures, first.additional_work) == (5, 4, 1, "observed")
    clock.now += timedelta(seconds=60)
    second = shared()
    assert (second.jobs_examined, second.jobs_closed, second.credits_released, second.failures) == (3, 2, 2, 1)
    assert expected[0].status == "PENDING" and all(job.status == "FAILED" for job in expected[1:])
    monkeypatch.setattr(execution, "recover_job", original)
    clock.now += timedelta(seconds=60)
    assert shared().jobs_closed == 1


def test_broker_failure_stops_due_dispatch_and_respects_retry_time(db_session, clock, monkeypatch, caplog):
    rows = [prepare(db_session) for _ in range(3)]
    rows.sort(key=lambda row: row[2].id)
    due, another, future = [db_session.get(DispatchOutbox, row[2].id) for row in rows]
    future.next_attempt_at = clock.now + timedelta(seconds=20)
    calls = []

    def broker(task, **kwargs):
        calls.append(kwargs["task_id"])
        raise ConnectionError("private broker diagnostic")

    monkeypatch.setattr(celery_app, "send_task", broker)
    previous_formatter = caplog.handler.formatter
    caplog.handler.setFormatter(SafeEventFormatter("worker", ()))
    try:
        with caplog.at_level(logging.INFO):
            result = shared()
        events = [json.loads(line) for line in caplog.text.splitlines()]
    finally:
        caplog.handler.setFormatter(previous_formatter)
    assert (result.status, result.outbox_attempts, result.outbox_acknowledged) == ("broker_unavailable", 1, 0)
    assert calls == [due.id] and due.state == "uncertain"
    assert another.attempts == future.attempts == 0
    summary = next(item for item in events if item["event"] == "maintenance.pass_finished")
    broker_event = next(item for item in events if item["event"] == "outbox.publication_unconfirmed")
    assert summary["maintenance_id"] == broker_event["maintenance_id"] == result.maintenance_id
    assert summary["maintenance_summary"]["outbox_attempts"] == 1
    assert summary["maintenance_summary"]["outbox_acknowledged"] == 0
    assert "private broker diagnostic" not in json.dumps(events)


@pytest.mark.parametrize("phase", ["execution", "provider", "credit"])
def test_sql_outage_ends_work_without_repeated_dependency_calls(db_session, clock, monkeypatch, phase):
    modules = {"execution": (execution, "execution_candidates"), "provider": (financial, "provider_candidates"),
               "credit": (financial, "credit_candidates")}
    calls = []

    def unavailable(*args, **kwargs):
        calls.append(phase)
        raise OperationalError("synthetic", {}, ConnectionError())

    monkeypatch.setattr(*modules[phase], unavailable)
    result = shared()
    assert result.status == "dependency_unavailable" and result.failures == 1 and calls == [phase]


def test_lease_and_time_budget_prevent_starting_another_item(db_session, clock, monkeypatch):
    rows = [prepare(db_session) for _ in range(2)]
    for _, _, job in rows:
        job.lease_expires_at = clock.now
    fake_time = SimpleNamespace(value=0)
    monkeypatch.setattr(maintenance, "time", SimpleNamespace(monotonic=lambda: fake_time.value))
    recover = execution.recover_job

    def use_time(*args, **kwargs):
        outcome = recover(*args, **kwargs)
        fake_time.value = 11
        return outcome

    monkeypatch.setattr(execution, "recover_job", use_time)
    result = shared()
    assert (result.status, result.jobs_examined, result.credits_released, result.outbox_attempts) == (
        "work_budget_exhausted", 1, 0, 0,
    )
    assert sum(job.status == "PENDING" for _, _, job in rows) == 1


def test_stale_authority_cannot_send_after_attempt_is_reserved(db_session, clock, monkeypatch):
    principal, _, job = prepare(db_session)
    original = relay._reserve_attempt

    def reserve_then_expire(*args, **kwargs):
        result = original(*args, **kwargs)
        clock.now += timedelta(seconds=coordination.LEASE_SECONDS)
        return result

    monkeypatch.setattr(relay, "_reserve_attempt", reserve_then_expire)
    monkeypatch.setattr(celery_app, "send_task", lambda *_, **__: pytest.fail("Expired lease cannot publish"))
    token = current_principal.set(principal)
    try:
        result = maintenance.maintain_owner()
    finally:
        current_principal.reset(token)
    assert result.status == "authority_lost" and result.outbox_attempts == 0
    assert db_session.get(DispatchOutbox, job.id).state == "publishing"


def test_time_budget_does_not_consume_an_already_reserved_send(db_session, clock, monkeypatch):
    rows = sorted([prepare(db_session), prepare(db_session)], key=lambda row: row[2].id)
    fake_time = SimpleNamespace(value=0)
    monkeypatch.setattr(maintenance, "time", SimpleNamespace(monotonic=lambda: fake_time.value))
    reserve_attempt = relay._reserve_attempt
    calls = []

    def reserve_then_reach_budget(*args, **kwargs):
        attempt = reserve_attempt(*args, **kwargs)
        fake_time.value = 11
        return attempt

    monkeypatch.setattr(relay, "_reserve_attempt", reserve_then_reach_budget)
    monkeypatch.setattr(celery_app, "send_task", lambda *_, **kwargs: calls.append(kwargs["task_id"]))
    result = shared()
    assert (result.status, result.outbox_attempts, result.outbox_acknowledged) == ("work_budget_exhausted", 1, 1)
    assert calls == [rows[0][2].id]
    assert db_session.get(DispatchOutbox, rows[1][2].id).attempts == 0


@pytest.mark.parametrize("phase", ["claim", "completion"])
def test_coordination_errors_are_reported_without_uncommitted_success(db_session, clock, monkeypatch, phase):
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic commit failure")

    monkeypatch.setattr(coordination, "acquire" if phase == "claim" else "finish", fail)
    result = shared()
    assert result.status == ("claim_failed" if phase == "claim" else "completion_failed")
    assert result.failures == 1 and result.credits_released == 0
    row = db_session.get(MaintenanceClaim, "shared")
    assert (row is None) if phase == "claim" else row.token == result.maintenance_id


def test_claim_commit_failure_rolls_back_and_leaves_scope_recoverable(db_session, clock, monkeypatch):
    def factory():
        session = Session(bind=db_session.connection(), join_transaction_mode="create_savepoint")

        def fail(_):
            raise RuntimeError("synthetic final commit error")

        sqlalchemy_event.listen(session, "before_commit", fail)
        return session

    with monkeypatch.context() as patch:
        patch.setattr(database_runtime, "get_session_factory", lambda: factory)
        patch.setattr(coordination, "database_session", database_runtime.database_session)
        result = shared()
    assert result.status == "claim_failed" and result.maintenance_id is None
    assert db_session.get(MaintenanceClaim, "shared") is None
    assert coordination.acquire("shared")[1] == "acquired"


@pytest.mark.parametrize("phase", ["provider", "credit"])
def test_settlement_failure_isolated_from_later_reservations(db_session, clock, monkeypatch, phase):
    rows = sorted([prepare(db_session), prepare(db_session)], key=lambda row: row[1].id)
    for _, _, job in rows:
        job.lease_expires_at = clock.now
    if phase == "provider":
        for principal, reservation, _ in rows:
            db_session.add(ProviderOperation(
                id=reservation.id, reservation_id=reservation.id, project_id=reservation.project_id,
                user_id=principal.user_id, kind="assistant", slot="", attempt=1,
                state="running", ceiling_usd=0, created_at=clock.now - timedelta(hours=1),
            ))
        boundary = "reconcile_provider_operation"
    else:
        boundary = "reconcile_failed_reservation"
    original = getattr(financial, boundary)

    def fail_one(identifier, **kwargs):
        if identifier == rows[0][1].id:
            raise RuntimeError("synthetic settlement write failure")
        return original(identifier, **kwargs)

    monkeypatch.setattr(financial, boundary, fail_one)
    result = shared()
    assert result.jobs_closed == 2 and result.failures == 1
    if phase == "provider":
        assert result.providers_reconciled == 1 and result.credits_released == 0
        assert [db_session.get(ProviderOperation, row[1].id).state for row in rows] == ["running", "needs_reconciliation"]
    else:
        assert result.credits_released == 1
        assert [row[1].state for row in rows] == ["reserved", "failed"]


def test_worker_invocations_ignore_maintenance_deliveries(monkeypatch):
    worker = importlib.import_module("app.workers.celery_app")
    calls = []
    monkeypatch.setattr(maintenance, "maintain_shared", lambda *, trigger: calls.append(trigger))
    extraction = SimpleNamespace(name=relay.TASK_NAMES["extraction"],
                                 request=SimpleNamespace(is_eager=False, headers={}))
    worker._maintain_ready_worker()
    worker._maintain_after_owned_task(extraction)
    extraction.request.headers[relay.MAINTENANCE_DELIVERY_HEADER] = True
    worker._maintain_after_owned_task(extraction)
    extraction.request.headers.clear()
    extraction.request.is_eager = True
    worker._maintain_after_owned_task(extraction)
    assert calls == ["worker_ready", "worker_postrun"]

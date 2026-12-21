"""Offline reconciliation controls using the real fenced extraction ledger."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import event as sqlalchemy_event, select, update
from sqlalchemy.orm import Session

from app.api import account as account_api
from app.db.models.account import AnalysisReservation, BudgetAccount, DispatchOutbox, ProviderOperation, UsageEvent, UserEntitlement
from app.db.repositories.job_repository import JobRepository
from app.db import session as database_runtime
from app.extraction import accounting
from app.services import account_usage, provider_admission, provider_settlement, usage_reconciliation as reconciliation
from app.services.execution_authority import current_execution, invalidate_execution
from tests.unit.test_account_entitlements import project
from tests.unit.test_bounded_extraction import admit, owned, unclaimed


@pytest.fixture
def local_reconciliation(db_session, monkeypatch):
    @contextmanager
    def transaction():
        with db_session.begin_nested():
            yield db_session

    monkeypatch.setattr(reconciliation, "database_session", transaction)
    monkeypatch.setattr(provider_admission, "database_session", transaction)


def _budgets(session):
    return dict(session.execute(select(BudgetAccount.id, BudgetAccount.reserved_usd)).all())


def _held_execution(session, owned, *, code="STALE_EXECUTION"):
    claim = current_execution.get()
    assert invalidate_execution(session, claim)
    _, _, reservation, job, _ = owned
    assert job.error_code == code
    reservation.state = "needs_reconciliation"
    session.flush()


def _resolve_credit(reservation):
    return reconciliation.reconcile_failed_reservation(reservation.id, owner_user_id=reservation.user_id)


def _resolve_operation(reservation, identifier):
    return reconciliation.reconcile_no_send_operation(identifier, owner_user_id=reservation.user_id)


@pytest.mark.parametrize("problem", ["publication", "completion", "missing_event", "conflict", "audit_write"])
def test_automatic_ended_credit_revalidates_evidence_and_rolls_back(
    db_session, owned, local_reconciliation, monkeypatch, problem,
):
    from sqlalchemy import delete

    principal, _, reservation, job, _ = owned
    identifier = admit(db_session, owned)
    accounting.claim(db_session, identifier, principal)
    accounting.finish(db_session, identifier, "completed", response_status=200, verified_duration=30)
    _held_execution(db_session, owned)
    money = _budgets(db_session)
    if problem == "publication":
        job.index_publication_digest = "a" * 64
    elif problem == "completion":
        reservation.completion_mode = "deterministic"
    elif problem == "missing_event":
        db_session.execute(delete(UsageEvent).where(
            UsageEvent.event_key == provider_settlement.OUTCOME_EVENT + ":" + identifier,
        ))
    elif problem == "conflict":
        assert accounting.settle_outcome(db_session, identifier, "unavailable", response_status=404).decision == "conflict"
    else:
        original = reconciliation.event

        def fail_after_audit(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("synthetic-audit-write-failure")

        monkeypatch.setattr(reconciliation, "event", fail_after_audit)
    db_session.flush()
    if problem == "audit_write":
        with pytest.raises(RuntimeError, match="synthetic-audit-write"):
            _resolve_credit(reservation)
    else:
        result = _resolve_credit(reservation)
        assert result.credits_released == 0 and result.review_required
    assert reservation.state == "needs_reconciliation"
    assert db_session.get(UserEntitlement, principal.user_id).reserved == 1
    assert _budgets(db_session) == money
    assert db_session.scalar(select(UsageEvent.id).where(
        UsageEvent.reference_id == reservation.id, UsageEvent.kind == "automatic_credit_release",
    )) is None


def test_verified_ended_failure_releases_credit_and_preserves_exposure(db_session, owned, local_reconciliation, monkeypatch):
    principal, pid, reservation, job, _ = owned
    monkeypatch.setattr("app.extraction.policy.observed_price", lambda *_: None)
    identifier = admit(db_session, owned)
    accounting.claim(db_session, identifier, principal)
    assert accounting.finish(db_session, identifier, "completed", response_status=200, verified_duration=30)
    JobRepository(db_session).fail(job.id, error_code="NEEDS_RECONCILIATION", error_message="Synthetic failed ingestion")
    job.lease_expires_at = None
    reservation.state = "needs_reconciliation"
    db_session.flush()

    ceilings = _budgets(db_session)
    assert account_usage.execution_counts(account_usage.reservation_executions(
        db_session, principal.user_id, held_only=True,
    )) == {"active_executions": 0, "unverified_executions": 0}
    assert account_usage.balance(db_session, principal.user_id) == {"available": 4, "reserved": 1, "completed": 0, "granted": 5}
    with pytest.raises(HTTPException) as duplicate:
        account_usage.reserve(db_session, principal, pid, "same-project-blocked")
    assert duplicate.value.status_code == 409
    result = _resolve_credit(reservation)
    assert (result.reason, result.credits_released, result.changed, result.execution_active) == (
        "credit_released", 1, True, False,
    )
    operation = db_session.get(ProviderOperation, identifier)
    assert operation.state == "completed" and operation.state not in provider_settlement.UNRESOLVED_STATES
    assert operation.provider_details["cost_status"] == "pricing_unavailable"
    assert operation.provider_details["actual_billed_cost_usd"] is None
    assert operation.provider_details.get("known_billable_quantity") is None
    assert db_session.get(DispatchOutbox, f"index:{job.id}") is None
    assert _resolve_credit(reservation).credits_released == 0
    assert len(db_session.scalars(select(UsageEvent).where(
        UsageEvent.reference_id == reservation.id, UsageEvent.kind == "automatic_credit_release",
    )).all()) == 1
    next_project = project(db_session, principal)
    newer, created = account_usage.reserve(db_session, principal, next_project, "next-project-allowed")
    assert created and newer.id != reservation.id
    assert account_usage.balance(db_session, principal.user_id)["available"] == 4
    assert _budgets(db_session) == ceilings and job.error_code == "NEEDS_RECONCILIATION"
    assert len(db_session.scalars(select(ProviderOperation)).all()) == 1


def test_account_api_distinguishes_held_terminal_and_active_work(db_session, owned, monkeypatch):
    principal, project_id, reservation, job, _ = owned
    _held_execution(db_session, owned)

    @contextmanager
    def database():
        yield db_session

    monkeypatch.setattr(account_api, "database_session", database)
    account = account_api.account()
    usage = account_api.usage()
    project_usage = account_api.project_usage(project_id)
    assert account["active_executions"] == usage["active_executions"] == 0
    assert account["usage"]["reserved"] == usage["balance"]["reserved"] == 1
    disposition = {
        "job_id": job.id, "job_status": "FAILED", "execution_state": "terminal",
        "credit_disposition": "held", "reconciliation_required": True,
    }
    assert usage["analyses"][0]["id"] == reservation.id
    assert all(usage["analyses"][0][key] == project_usage[key] == value for key, value in disposition.items())
    account_usage.reserve(db_session, principal, project(db_session, principal), "pending-job-link")
    assert account_api.account()["unverified_executions"] == 1


def test_age_marker_closes_verified_undispatched_work_only_after_deadline(db_session, owned, monkeypatch):
    principal, _, reservation, job, settings = owned
    settings.extraction_max_concurrent_operations = 1
    identifier = admit(db_session, owned)
    row = db_session.get(ProviderOperation, identifier)
    row.created_at = datetime.now(UTC) - timedelta(hours=2)
    db_session.flush()
    assert reconciliation.mark_uncertain_operations(db_session) == 0
    assert row.state == "admitted"

    now = datetime.now(UTC)
    monkeypatch.setattr(reconciliation, "database_now", lambda _: now)
    job.lease_expires_at = now - timedelta(seconds=1)
    db_session.flush()
    assert reconciliation.mark_uncertain_operations(db_session) == 1
    assert job.status == "FAILED" and row.state == "safe_failure"
    assert account_usage.balance(db_session, principal.user_id)["reserved"] == 1
    assert reservation.state in {"processing", "needs_reconciliation"}


@pytest.mark.parametrize("phase", ["queued", "recovering", "unknown"])
def test_nonterminal_or_unverified_legacy_work_blocks_admission(db_session, unclaimed, phase):
    principal, _, reservation, job, _ = unclaimed
    if phase == "recovering":
        job.status = "CHUNKING"
        job.execution_generation = 2
        job.lease_expires_at = None
        reservation.state = "processing"
    if phase == "unknown":
        reservation.job_id = None
    db_session.flush()
    counts = account_usage.execution_counts(account_usage.reservation_executions(db_session, principal.user_id, held_only=True))
    assert counts == ({"active_executions": 0, "unverified_executions": 1} if phase == "unknown"
                      else {"active_executions": 1, "unverified_executions": 0})
    with pytest.raises(HTTPException) as blocked:
        account_usage.reserve(db_session, principal, project(db_session, principal), "another-queued")
    assert blocked.value.status_code == 409


def test_admission_refreshes_preloaded_entitlement_under_lock(db_session, owned):
    principal, _, _, _, _ = owned
    _held_execution(db_session, owned)
    entitlement = db_session.get(UserEntitlement, principal.user_id)
    db_session.execute(update(UserEntitlement).where(UserEntitlement.user_id == principal.user_id)
                       .values(consumed=4).execution_options(synchronize_session=False))
    assert entitlement.consumed == 0
    with pytest.raises(HTTPException) as denied:
        account_usage.reserve(db_session, principal, project(db_session, principal), "limits-fresh-balance")
    assert denied.value.status_code == 403 and entitlement.consumed == 4
    assert account_usage.balance(db_session, principal.user_id)["available"] == 0


@pytest.mark.parametrize("operation_exists", [False, True])
@pytest.mark.parametrize("protection", ["publication", "completion"])
def test_no_send_credit_release_respects_publication_and_completion(
    db_session, owned, local_reconciliation, operation_exists, protection,
):
    principal, _, reservation, job, _ = owned
    identifier = admit(db_session, owned) if operation_exists else None
    _held_execution(db_session, owned)
    if operation_exists:
        assert _resolve_operation(reservation, identifier).decision == "verified_no_send"
    if protection == "publication":
        job.index_publication_digest = "a" * 64
    else:
        reservation.completion_mode = "deterministic"
    db_session.flush()
    money = _budgets(db_session)
    preview = reconciliation.inspect_failed_reconciliation(reservation.id, owner_user_id=principal.user_id)
    assert (preview.reason, preview.changed, preview.credits_released) == (
        "publication_or_completion_protected", False, 0,
    )
    for _ in range(2):
        decision = _resolve_credit(reservation)
        assert (decision.reason, decision.changed, decision.credits_released) == (
            "publication_or_completion_protected", False, 0,
        )
    db_session.expire_all()
    entitlement = db_session.get(UserEntitlement, principal.user_id)
    assert (reservation.state, entitlement.reserved, entitlement.consumed) == ("needs_reconciliation", 1, 0)
    assert _budgets(db_session) == money
    assert db_session.scalar(select(UsageEvent.id).where(
        UsageEvent.reference_id == reservation.id, UsageEvent.kind == "analysis_failed",
    )) is None
    if operation_exists:
        assert db_session.get(ProviderOperation, identifier).state == "safe_failure"


@pytest.mark.parametrize("operation_exists", [False, True])
def test_no_send_and_single_credit_release_preserve_monetary_ceilings(
    db_session, owned, local_reconciliation, operation_exists,
):
    principal, _, reservation, job, _ = owned
    if operation_exists:
        identifier = admit(db_session, owned)
        assert _resolve_operation(reservation, identifier).decision == "no_send_unverified"
    assert _resolve_credit(reservation).execution_active is True
    _held_execution(db_session, owned)
    ceilings = _budgets(db_session)
    if operation_exists:
        assert _resolve_credit(reservation).reason == "unresolved_provider_operation"
        decision = _resolve_operation(reservation, identifier)
        assert (decision.decision, decision.changed, decision.capacity_released) == ("verified_no_send", True, True)
        assert _resolve_operation(reservation, identifier).decision == "duplicate"
        operation = db_session.get(ProviderOperation, identifier)
        assert operation.state == "safe_failure" and operation.reserved_quantity == 1
        assert operation.provider_details["known_billable_quantity"] == 0
        assert operation.provider_details["actual_billed_cost_usd"] is None
    preview = reconciliation.inspect_failed_reconciliation(reservation.id, owner_user_id=principal.user_id)
    assert (preview.reason, preview.changed, preview.execution_active) == ("eligible", False, False)
    result = _resolve_credit(reservation)
    assert (result.reason, result.changed, result.credits_released) == ("credit_released", True, 1)
    entitlement = db_session.get(UserEntitlement, principal.user_id)
    assert (reservation.state, entitlement.reserved, entitlement.consumed) == ("failed", 0, 0)
    assert _resolve_credit(reservation).reason == "already_closed"
    assert account_usage.balance(db_session, principal.user_id)["available"] == 5
    assert job.status == "FAILED" and _budgets(db_session) == ceilings
    assert len(db_session.scalars(select(UsageEvent).where(UsageEvent.event_key == f"analysis_failed:{reservation.id}")).all()) == 1


def test_unknown_dispatch_and_wrong_owner_remain_protected(db_session, owned, local_reconciliation):
    principal, _, reservation, _, _ = owned
    identifier = admit(db_session, owned)
    accounting.claim(db_session, identifier, principal)
    _held_execution(db_session, owned)
    assert reconciliation.reconcile_no_send_operation(identifier, owner_user_id="wrong-owner").decision == "identity_unverified"
    assert reconciliation.reconcile_failed_reservation(reservation.id, owner_user_id="wrong-owner").reason == "identity_unverified"
    assert _resolve_operation(reservation, identifier).decision == "no_send_unverified"
    assert _resolve_credit(reservation).reason == "unresolved_provider_operation"
    assert db_session.get(ProviderOperation, identifier).state == "running"
    assert account_usage.balance(db_session, principal.user_id)["reserved"] == 1


def test_confirmed_late_response_records_once_and_conflict_cannot_replace_it(db_session, owned, local_reconciliation):
    principal, _, reservation, job, _ = owned
    identifier = admit(db_session, owned)
    accounting.claim(db_session, identifier, principal)
    assert accounting.finish(db_session, identifier, "needs_reconciliation")
    _held_execution(db_session, owned)
    late = accounting.settle_outcome(db_session, identifier, "completed", response_status=200, verified_duration=30)
    assert (late.decision, late.capacity_released, late.response_accepted) == ("recorded", True, False)
    assert accounting.settle_outcome(db_session, identifier, "completed", response_status=200,
                                     verified_duration=30).decision == "duplicate"
    assert accounting.settle_outcome(db_session, identifier, "unavailable", response_status=404).decision == "conflict"
    assert not accounting.settle_outcome(db_session, identifier, "unavailable", response_status=404).changed
    outcome, conflict = [
        db_session.scalar(select(UsageEvent).where(UsageEvent.kind == kind))
        for kind in (provider_settlement.OUTCOME_EVENT, provider_settlement.CONFLICT_EVENT)
    ]
    assert outcome.details["response_status"] == 200 and outcome.details["attempt"] == 1
    assert outcome.details["job_id"] == job.id and outcome.details["actual_billed_cost_usd"] is None
    assert conflict.details["response_status"] == 404
    assert (job.status, reservation.state, db_session.get(ProviderOperation, identifier).state) == (
        "FAILED", "needs_reconciliation", "completed",
    )
    assert _resolve_credit(reservation).reason == "provider_evidence_insufficient"


def test_adapter_records_ended_response_without_restoring_expired_authority(db_session, owned):
    principal, _, reservation, job, _ = owned
    identifier = admit(db_session, owned)
    accounting.claim(db_session, identifier, principal)
    job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db_session.flush()
    assert accounting.finish_current(identifier, "completed", response_status=200, verified_duration=30) is False
    assert db_session.get(ProviderOperation, identifier).state == "completed"
    assert (job.status, reservation.state) == ("EXTRACTING_METADATA", "processing")


def test_general_admitted_state_is_not_no_send_proof(db_session, owned, local_reconciliation):
    principal, pid, reservation, _, _ = owned
    identifier = provider_admission.admit(db_session, principal, pid, "semantic", rate=False)
    _held_execution(db_session, owned)
    assert _resolve_operation(reservation, identifier).decision == "no_send_unverified"
    assert _resolve_credit(reservation).reason == "unresolved_provider_operation"
    assert provider_admission.finish(identifier, known_response=False).review_required
    assert provider_admission.finish(identifier, known_response=True).decision == "recorded"
    assert db_session.get(ProviderOperation, identifier).state == "completed"
    assert _resolve_credit(reservation).credits_released == 1
    assert _resolve_credit(reservation).credits_released == 0


@pytest.mark.parametrize("write", ["provider_evidence", "provider_disposition", "credit_settlement", "transaction_exit"])
def test_settlement_failures_roll_back_entire_decision(db_session, owned, local_reconciliation, monkeypatch, write):
    principal, _, reservation, _, _ = owned
    if write.startswith("provider"):
        identifier = admit(db_session, owned)
    _held_execution(db_session, owned)
    ceilings = _budgets(db_session)

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic write failure")

    with monkeypatch.context() as patch:
        if write == "provider_evidence":
            patch.setattr(provider_settlement, "event", fail)
        elif write == "provider_disposition":
            patch.setattr(reconciliation, "event", fail)
        elif write == "credit_settlement":
            patch.setattr(account_usage, "event", fail)
        else:
            def transaction_factory():
                session = Session(bind=db_session.connection(), join_transaction_mode="create_savepoint")
                sqlalchemy_event.listen(session, "before_commit", fail)
                return session

            patch.setattr(database_runtime, "get_session_factory", lambda: transaction_factory)
            patch.setattr(reconciliation, "database_session", database_runtime.database_session)

        with pytest.raises(RuntimeError, match="synthetic write failure"):
            if write.startswith("provider"):
                _resolve_operation(reservation, identifier)
            else:
                _resolve_credit(reservation)
    db_session.expire_all()
    assert _budgets(db_session) == ceilings and account_usage.balance(db_session, principal.user_id)["reserved"] == 1
    assert db_session.get(AnalysisReservation, reservation.id).state == "needs_reconciliation"
    assert not db_session.scalars(select(UsageEvent).where(UsageEvent.kind.in_((
        provider_settlement.OUTCOME_EVENT, "extraction_safe_failure", "analysis_failed",
    )))).all()
    if write.startswith("provider"):
        assert db_session.get(ProviderOperation, identifier).state == "admitted"

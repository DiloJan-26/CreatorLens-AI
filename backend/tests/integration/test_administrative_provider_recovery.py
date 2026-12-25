"""Exact operator decisions through isolated SQL and real admission boundaries."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.account import AnalysisReservation, AppUser, ProviderOperation, UsageEvent
from app.db.models.ingestion_job import IngestionJob
from app.extraction import accounting
from app.services import admitted_ingestion, legacy_reconciliation as legacy, operator_credit, operator_provider, source_recovery, usage_reconciliation
from app.services.account_usage import balance, event
from app.services.execution_authority import _utc, execution_scope, invalidate_execution
from app.services.operator_access import Operator, OperatorDenied
from app.services.provider_settlement import EXTERNAL_CLOSED, EXTERNAL_EVENT, OUTCOME_EVENT
from app.workers import dispatch_outbox
from tests.integration.test_historical_source_admission import (
    ALIAS, admission, budget_totals, draft, historical_operation, owner_scope, submit,
)
from tests.integration.test_source_recovery import open_claim
from tests.integration.test_legacy_reconciliation import approve, legacy_fixture
from tests.unit.test_account_entitlements import account
from tests.unit.test_bounded_extraction import URL, settings
from tests.unit.test_operator_credit import operator_env


def prepare(session, config):
    owner = account(session)
    identifier, _ = historical_operation(session, owner, config, uncertain=True)
    return owner, session.get(ProviderOperation, identifier)


def evidence_for(operation, **changes):
    return {
        "provider": "supadata", "provider_account_ref": "workspace-fixture",
        "support_case_ref": "case-fixture", "source_key": operation.provider_details["source_key"],
        "operation_created_at": _utc(operation.created_at).isoformat(), "attempt": operation.attempt,
        "confirmed_at": _utc(operation.created_at).isoformat(), "outcome": "ended",
        "request_id": "provider-request-id", "response_status": 200, **changes,
    }


def outcome_preview(operator, op, config, evidence=None):
    return operator_provider.preview_outcome(operator, op.user_id, op.reservation_id, op.id,
                                            evidence if evidence is not None else evidence_for(op), config)


def outcome_apply(operator, op, config, review):
    return operator_provider.apply_outcome(operator, op.user_id, op.reservation_id, op.id, review["preview"],
                                           confirmation=operator_provider.ACTION, settings=config)


def risk_preview(operator, op, config):
    return source_recovery.preview_source(operator, op.user_id, op.project_id, op.slot, config,
                                          uncertain_operation=op.id)


def risk_apply(operator, op, config, review):
    return source_recovery.apply_source(operator, op.user_id, op.project_id, op.slot, review["preview"],
                                        confirmation=source_recovery.UNCERTAIN_ACTION, settings=config,
                                        uncertain_operation=op.id)


@pytest.fixture
def old_operation(db_session, admission, operator_env, monkeypatch):
    _, config, _, _ = admission
    for module in (legacy, source_recovery, operator_provider, usage_reconciliation):
        monkeypatch.setattr(module, "database_session", admitted_ingestion.database_session)
    owner, old = prepare(db_session, config)
    return owner, old, config


@pytest.mark.parametrize("outcome", ["ended", "not_received"])
def test_external_evidence_unlocks_source_and_separate_credit(db_session, old_operation, operator_env, outcome):
    owner, old, config = old_operation
    evidence = evidence_for(old) if outcome == "ended" else evidence_for(
        old, outcome=outcome, request_id=None, response_status=None,
    )
    history, money = dict(old.provider_details), budget_totals(db_session)
    events = db_session.scalars(select(UsageEvent.id)).all()
    review = outcome_preview(operator_env, old, config, evidence)
    competitor = outcome_preview(operator_env, old, config, evidence)
    assert review["permitted"] and db_session.scalars(select(UsageEvent.id)).all() == events
    applied = outcome_apply(operator_env, old, config, review)
    assert outcome_apply(operator_env, old, config, review) == dict(applied, replayed=True)
    with pytest.raises(OperatorDenied, match="ALREADY_RESOLVED"):
        outcome_apply(operator_env, old, config, competitor)
    assert old.state == EXTERNAL_CLOSED and old.provider_details == history
    assert balance(db_session, owner.user_id)["reserved"] == 1
    assert not source_recovery.source_blocked(db_session, owner.user_id, history["source_key"])
    assert db_session.scalar(select(UsageEvent.id).where(UsageEvent.kind == OUTCOME_EVENT)) is None
    credit = operator_credit.preview_credit(operator_env, old.reservation_id, old.user_id)
    assert credit["permitted"] and credit["state"]["remaining_exposure"] == "actual_cost_unconfirmed"
    first = usage_reconciliation.reconcile_failed_reservation(old.reservation_id, owner_user_id=old.user_id)
    second = usage_reconciliation.reconcile_failed_reservation(old.reservation_id, owner_user_id=old.user_id)
    assert (first.credits_released, second.reason) == (1, "already_closed")
    assert balance(db_session, owner.user_id)["available"] == 5
    assert budget_totals(db_session) == money


@pytest.mark.parametrize(("changes", "reason"), [
    ({"outcome": "unknown"}, "EXTERNAL_EVIDENCE_INVALID"),
    ({"provider_account_ref": ""}, "EXTERNAL_EVIDENCE_INVALID"),
    ({"request_id": None}, "EXTERNAL_EVIDENCE_INVALID"),
    ({"source_key": "f" * 64}, "EXTERNAL_EVIDENCE_MISMATCH"),
    ({"attempt": 2}, "EXTERNAL_EVIDENCE_MISMATCH"),
])
def test_external_evidence_rejects_invalid_or_mismatched_facts(old_operation, operator_env, changes, reason):
    _, old, config = old_operation
    with pytest.raises(OperatorDenied, match=reason):
        outcome_preview(operator_env, old, config, evidence_for(old, **changes))


def test_scope_and_stale_outcome_preview(db_session, old_operation, operator_env, monkeypatch):
    _, old, config = old_operation
    for owner, operation in ((str(uuid4()), old.id), (old.user_id, str(uuid4()))):
        with pytest.raises(OperatorDenied, match="EXTERNAL_OPERATION_SCOPE_UNVERIFIED"):
            operator_provider.preview_outcome(operator_env, owner, old.reservation_id, operation,
                                              evidence_for(old), config)
    preview = outcome_preview(operator_env, old, config)
    old.provider_details = dict(old.provider_details, latency_ms=25)
    db_session.flush()
    with pytest.raises(OperatorDenied, match="STALE_PREVIEW"):
        outcome_apply(operator_env, old, config, preview)
    preview = outcome_preview(operator_env, old, config)
    from app.services import operator_access
    monkeypatch.setattr(operator_access, "database_now", lambda _: datetime.now(UTC) + timedelta(minutes=6))
    with pytest.raises(OperatorDenied, match="PREVIEW_EXPIRED"):
        outcome_apply(operator_env, old, config, preview)


def test_outcome_audit_and_operation_roll_back_together(db_session, old_operation, operator_env, monkeypatch):
    _, old, config = old_operation
    review = outcome_preview(operator_env, old, config)
    original = operator_provider.event

    def failed_write(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("simulated write failure")

    monkeypatch.setattr(operator_provider, "event", failed_write)
    with pytest.raises(RuntimeError, match="simulated write failure"):
        outcome_apply(operator_env, old, config, review)
    assert old.state == "needs_reconciliation"
    assert db_session.scalar(select(UsageEvent).where(UsageEvent.kind == EXTERNAL_EVENT)) is None


def test_late_adapter_conflict_restores_review_and_keeps_credit(db_session, old_operation, operator_env):
    owner, old, config = old_operation
    outcome_apply(operator_env, old, config, outcome_preview(operator_env, old, config))
    request = {"response_status": 200, "request_id": "provider-request-id"}
    first = accounting.settle_outcome(db_session, old.id, "completed", **request)
    assert first.decision == "corroborated" and not first.response_accepted
    assert accounting.settle_outcome(db_session, old.id, "completed", **request).decision == "duplicate"
    assert accounting.settle_outcome(db_session, old.id, "unavailable", response_status=404).decision == "conflict"
    assert old.state == "needs_reconciliation"
    assert source_recovery.source_blocked(db_session, owner.user_id, old.provider_details["source_key"])
    result = usage_reconciliation.reconcile_failed_reservation(old.reservation_id, owner_user_id=old.user_id)
    assert result.reason == "unresolved_provider_operation" and result.credits_released == 0
    assert balance(db_session, owner.user_id)["reserved"] == 1


@pytest.mark.parametrize("mixed_history", [False, True])
def test_risk_grant_binds_once_and_still_respects_hard_limits(
    db_session, admission, old_operation, operator_env, mixed_history, monkeypatch,
):
    client, _, _, _ = admission
    owner, old, config = old_operation
    if mixed_history:
        _, _, legacy_reservation, _, legacy_operations = legacy_fixture(db_session, owner=owner)
        legacy_review, closure = approve(operator_env, owner, legacy_reservation)
        historical_rows = [(row, dict(row.provider_details)) for row in legacy_operations]
    original_balance = balance(db_session, owner.user_id)
    config.extraction_max_concurrent_operations = 1
    assert risk_preview(operator_env, old, config)["reason"] == "extraction_capacity_unavailable"
    config.extraction_max_concurrent_operations = 2
    earlier_budgets = budget_totals(db_session)
    previous_limit = config.user_budget_usd
    config.user_budget_usd = str(earlier_budgets[owner.user_id])
    assert risk_preview(operator_env, old, config)["reason"] == "extraction_budget_unavailable"
    config.user_budget_usd = previous_limit
    with monkeypatch.context() as patch:
        calls = []
        recorded_closure = legacy.recorded_closure

        def record_call(session, reservation, job, project):
            calls.append(reservation.id)
            return recorded_closure(session, reservation, job, project)

        patch.setattr(legacy, "recorded_closure", record_call)
        review = risk_preview(operator_env, old, config)
    if mixed_history:
        assert calls == [legacy_reservation.id]
        inspected = [row for row in review["history"]["operations"] if row["reservation_id"] == legacy_reservation.id]
        assert len(inspected) == 2
        for row in inspected:
            assert not row["blocking"] and row["reason"] is None
            assert row["legacy_closure"] == {
                "audit_id": closure["audit_id"],
                "evidence_fingerprint": db_session.get(UsageEvent, closure["audit_id"]).details["evidence_fingerprint"],
            }
        assert legacy_review["eligible"]
    competing = risk_preview(operator_env, old, config)
    assert review["permitted"]
    before = dict(old.provider_details)
    result = risk_apply(operator_env, old, config, review)
    assert risk_apply(operator_env, old, config, review) == dict(result, replayed=True)
    with pytest.raises(OperatorDenied, match="ALREADY_AUTHORIZED"):
        risk_apply(operator_env, old, config, competing)
    project = draft(db_session, owner, first=ALIAS)
    assert balance(db_session, owner.user_id) == original_balance
    assert budget_totals(db_session) == earlier_budgets
    response = submit(client, owner, project)
    assert response.status_code == 202
    assert submit(client, owner, draft(db_session, owner), key="second-risk-analysis").status_code == 409
    bound = db_session.scalar(select(UsageEvent).where(UsageEvent.kind == source_recovery.BOUND))
    assert bound.reference_id == result["authorization_id"] and bound.details["job_id"] == response.json()["job_id"]
    with owner_scope(owner), execution_scope(open_claim(db_session, project, response.json()["job_id"], config)):
        for key, value, error in (
            ("extraction_max_concurrent_operations", 1, "EXTRACTION_CONCURRENCY_LIMIT"),
            ("user_budget_usd", str(earlier_budgets[owner.user_id]), "EXTRACTION_BUDGET_EXHAUSTED"),
        ):
            previous = getattr(config, key)
            setattr(config, key, value)
            with pytest.raises(HTTPException) as denied:
                accounting.admit(db_session, owner, project, "content_1", URL, "youtube", "metadata",
                                 settings=config, rate=False)
            assert denied.value.failure.code == error
            setattr(config, key, previous)
        operation = accounting.begin_current(project, "content_1", URL, "youtube", "metadata")
        with pytest.raises(accounting.ExtractionSafetyError):
            accounting.claim(db_session, operation, owner)
    assert old.state == "needs_reconciliation" and old.provider_details == before
    assert db_session.get(AnalysisReservation, old.reservation_id).state == "needs_reconciliation"
    assert balance(db_session, owner.user_id)["reserved"] == original_balance["reserved"] + 1
    budgets_now = budget_totals(db_session)
    assert budgets_now.keys() == earlier_budgets.keys()
    for identity in (owner.user_id, "global"):
        assert budgets_now[identity] - earlier_budgets[identity] == db_session.get(ProviderOperation, operation).ceiling_usd
    if mixed_history:
        assert legacy_reservation.state == "needs_reconciliation"
        assert all(row.state == "completed" and row.provider_details == details for row, details in historical_rows)


@pytest.mark.parametrize("change", ["expired", "modern", "legacy"])
def test_expired_grant_and_changed_evidence_block_dispatch(
    db_session, admission, old_operation, operator_env, monkeypatch, change,
):
    client, _, _, _ = admission
    owner, old, config = old_operation
    if change == "legacy":
        _, _, reservation, _, operations = legacy_fixture(db_session, owner=owner)
        approve(operator_env, owner, reservation)
    result = risk_apply(operator_env, old, config, risk_preview(operator_env, old, config))
    grant = db_session.get(UsageEvent, result["authorization_id"])
    project = draft(db_session, owner)
    response = submit(client, owner, project)
    assert response.status_code == 202
    with owner_scope(owner), execution_scope(open_claim(db_session, project, response.json()["job_id"], config)):
        operation = accounting.admit(db_session, owner, project, "content_1", URL, "youtube", "metadata",
                                     settings=config, rate=False)
    claim_job = db_session.get(IngestionJob, response.json()["job_id"])
    from app.services.execution_authority import ExecutionClaim
    new = db_session.get(ProviderOperation, operation)
    claim = ExecutionClaim(claim_job.id, project, new.reservation_id, owner.user_id,
                           "extraction", claim_job.execution_generation)
    expiry = datetime.fromtimestamp(grant.details["expires_at"], UTC)
    if change == "expired":
        monkeypatch.setattr(source_recovery, "database_now", lambda _: expiry)
    elif change == "modern":
        old.provider_details = dict(old.provider_details, latency_ms=123)
        db_session.flush()
    else:
        with owner_scope(owner):
            assert accounting.settle_outcome(db_session, operations[0].id, "unavailable", response_status=404).decision == "conflict"
    with owner_scope(owner), execution_scope(claim), pytest.raises(HTTPException) as rejected:
        accounting.claim(db_session, operation, owner)
    assert rejected.value.failure.code == "HISTORICAL_EXTRACTION_REVIEW"
    assert new.state == "admitted" and risk_preview(operator_env, old, config)["reason"] == "already_authorized"


@pytest.mark.parametrize("mismatch", ["owner", "fingerprint"])
def test_mixed_history_rejects_missing_or_mismatched_legacy_audit(db_session, old_operation, operator_env, mismatch):
    owner, old, config = old_operation
    _, _, reservation, _, _ = legacy_fixture(db_session, owner=owner)
    assert risk_preview(operator_env, old, config)["reason"] == "historical_execution_not_verified_closed"
    review = legacy.preview_legacy(operator_env, owner.user_id, reservation.id)
    assert review["eligible"] and not review["already_resolved"]
    audit_owner = account(db_session).user_id if mismatch == "owner" else owner.user_id
    from app.services.hash_service import hash_payload
    fingerprint = hash_payload(review["evidence"]) if mismatch == "owner" else "f" * 64
    event(db_session, audit_owner, legacy.AUDIT, reservation.id, {"evidence_fingerprint": fingerprint})
    denied = risk_preview(operator_env, old, config)
    assert not denied["permitted"] and denied["reason"] == "historical_execution_not_verified_closed"
    assert "preview" not in denied


def test_mixed_history_rejects_legacy_evidence_changes_before_apply(db_session, old_operation, operator_env):
    owner, old, config = old_operation
    _, _, reservation, _, operations = legacy_fixture(db_session, owner=owner)
    approve(operator_env, owner, reservation)
    preview = risk_preview(operator_env, old, config)
    assert preview["permitted"]
    # Changing the other slot invalidates the reservation's closure fingerprint.
    operations[-1].provider_details = dict(operations[-1].provider_details, latency_ms=27)
    db_session.flush()
    with pytest.raises(OperatorDenied, match="STALE_PREVIEW"):
        risk_apply(operator_env, old, config, preview)
    denied = risk_preview(operator_env, old, config)
    assert not denied["permitted"]
    assert db_session.scalar(select(UsageEvent.id).where(UsageEvent.kind == source_recovery.GRANTED)) is None


def test_verified_legacy_closure_does_not_allow_two_uncertain_operations(db_session, old_operation, operator_env):
    owner, first, config = old_operation
    _, _, reservation, _, _ = legacy_fixture(db_session, owner=owner)
    approve(operator_env, owner, reservation)
    outcome_apply(operator_env, first, config, outcome_preview(operator_env, first, config))
    second_id, _ = historical_operation(db_session, owner, config, uncertain=True)
    second = db_session.get(ProviderOperation, second_id)
    preview = risk_preview(operator_env, second, config)
    assert preview["permitted"]

    assert accounting.settle_outcome(db_session, first.id, "unavailable", response_status=404).decision == "conflict"
    with pytest.raises(OperatorDenied, match="STALE_PREVIEW"):
        risk_apply(operator_env, second, config, preview)
    denied = risk_preview(operator_env, second, config)
    assert not denied["permitted"] and denied["reason"] == "historical_provider_evidence_unresolved"
    operations = {row["id"]: row for row in denied["history"]["operations"]}
    assert operations[first.id]["reason"] == "historical_provider_evidence_unresolved"
    assert all(not row["blocking"] and row["reason"] is None for row in operations.values()
               if row["reservation_id"] == reservation.id)


def verify_administrative_recovery_races(engine, monkeypatch):
    @contextmanager
    def database():
        with Session(engine, expire_on_commit=False) as session, session.begin():
            yield session

    # The disposable gate already has a counted metadata fixture. Model it,
    # the uncertain operation, and one available slot.
    config = settings(extraction_max_concurrent_operations=3)
    with database() as session:
        admin = account(session)
        session.get(AppUser, admin.user_id).role = "admin"
        owner, old = prepare(session, config)
        _, _, legacy_reservation, _, legacy_operations = legacy_fixture(session, owner=owner)
        first, second = draft(session, owner), draft(session, owner, first=ALIAS)
    operator = Operator(admin, int(datetime.now(UTC).timestamp()) + 900, b"fixture-operator-race-key" * 2, "fixture")

    def race(action, values):
        barrier = Barrier(2)

        def compete(value):
            barrier.wait(timeout=10)
            try:
                return action(value)
            except OperatorDenied as exc:
                return str(exc)
            except HTTPException as exc:
                return exc.failure.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(compete, values))

    with monkeypatch.context() as patch:
        for module in (legacy, operator_provider, source_recovery, usage_reconciliation, admitted_ingestion):
            patch.setattr(module, "database_session", database)
        patch.setattr(admitted_ingestion, "get_settings", lambda: config)
        patch.setattr(admitted_ingestion, "enforce_rate", lambda *_: None)
        patch.setattr(admitted_ingestion, "maintain_owner", lambda **_: None)
        patch.setattr(dispatch_outbox, "dispatch", lambda **_: None)
        approve(operator, owner, legacy_reservation)
        previews = [risk_preview(operator, old, config) for _ in range(2)]
        outcomes = race(lambda review: risk_apply(operator, old, config, review), previews)
        assert len([value for value in outcomes if isinstance(value, dict)]) == 1
        assert "SOURCE_RECOVERY_ALREADY_AUTHORIZED" in outcomes

        def admit_project(project):
            with owner_scope(owner):
                return admitted_ingestion.start(project, project)

        outcomes = race(admit_project, (first, second))
        winner, = [value for value in outcomes if not isinstance(value, str)]
        assert "HISTORICAL_EXTRACTION_REVIEW" in outcomes

        # Stage a paid operation, then commit contradictory legacy evidence
        # before the worker claims dispatch in a separate transaction.
        with owner_scope(owner), database() as session:
            claim = open_claim(session, winner.project_id, winner.job_id, config)
            with execution_scope(claim):
                new_operation = accounting.admit(session, owner, winner.project_id, "content_1", URL,
                                                 "youtube", "metadata", settings=config, rate=False)
        with database() as session:
            assert accounting.settle_outcome(
                session, legacy_operations[0].id, "unavailable", response_status=404,
            ).decision == "conflict"
        with owner_scope(owner), execution_scope(claim), database() as session:
            with pytest.raises(HTTPException) as denied:
                accounting.claim(session, new_operation, owner)
            assert denied.value.failure.code == "HISTORICAL_EXTRACTION_REVIEW"
            staged = session.get(ProviderOperation, new_operation)
            assert staged.state == "admitted" and not accounting.dispatch_recorded(session, staged)
            assert invalidate_execution(session, claim)
        assert usage_reconciliation.reconcile_no_send_operation(
            new_operation, owner_user_id=owner.user_id,
        ).capacity_released
        assert usage_reconciliation.reconcile_failed_reservation(
            claim.reservation_id, owner_user_id=owner.user_id,
        ).credits_released == 1

        previews = [outcome_preview(operator, old, config) for _ in range(2)]
        outcomes = race(lambda review: outcome_apply(operator, old, config, review), previews)
        assert len([value for value in outcomes if isinstance(value, dict)]) == 1
        assert "EXTERNAL_OPERATION_ALREADY_RESOLVED" in outcomes
        outcomes = race(lambda _: usage_reconciliation.reconcile_failed_reservation(
            old.reservation_id, owner_user_id=old.user_id,
        ), (1, 2))
        assert sum(value.credits_released for value in outcomes) == 1
        with database() as session:
            assert session.get(ProviderOperation, old.id).state == EXTERNAL_CLOSED
            assert session.get(AnalysisReservation, legacy_reservation.id).state == "needs_reconciliation"
            assert balance(session, old.user_id)["reserved"] == 1
            assert len(session.scalars(select(UsageEvent).where(
                UsageEvent.kind == EXTERNAL_EVENT, UsageEvent.reference_id == old.id,
            )).all()) == 1

        with database() as session:
            _, second_operation = prepare(session, config)
        review = outcome_preview(operator, second_operation, config)

        def late_or_review(action):
            if action == "operator":
                return outcome_apply(operator, second_operation, config, review)
            with database() as session:
                result = accounting.settle_outcome(session, second_operation.id, "completed",
                                                    response_status=200, request_id="provider-request-id")
                assert not result.response_accepted
                return result.decision

        administrative, adapter = race(late_or_review, ("operator", "adapter"))
        with database() as session:
            row = session.get(ProviderOperation, second_operation.id)
            if isinstance(administrative, dict):
                assert (row.state, adapter) == (EXTERNAL_CLOSED, "corroborated")
            else:
                assert administrative == "EXTERNAL_OPERATION_NOT_UNRESOLVED"
                assert (row.state, adapter) == ("completed", "recorded")

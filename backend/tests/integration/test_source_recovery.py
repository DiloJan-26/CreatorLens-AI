from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app import operator_cli
from app.db.models.account import AnalysisReservation, AppUser, ProviderOperation, RevokedSession, UsageEvent
from app.db.models.content_item import ContentItem
from app.db.models.ingestion_job import IngestionJob
from app.extraction import accounting, youtube_enrichment
from app.services import admitted_ingestion, execution_authority as authority, source_recovery as recovery
from app.services.account_usage import balance
from app.services.operator_access import OperatorDenied
from app.services.provider_settlement import ProviderDecision
from app.workers import ingestion_tasks, job_runtime
from tests.integration.test_historical_source_admission import (
    ALIAS, admission, budget_totals, draft, historical_operation, owner_scope, project_rows, submit,
)
from tests.unit.test_account_entitlements import account
from tests.unit.test_bounded_extraction import URL
from tests.unit.test_operator_credit import operator_env


@pytest.fixture
def recovery_database(admission, monkeypatch):
    monkeypatch.setattr(recovery, "database_session", admitted_ingestion.database_session)
    # Exercise authorizations admitted by R2-C before the evidence policy upgrade.
    monkeypatch.setattr(admitted_ingestion, "historical_source_blocked", preupgrade_source_blocked)
    return admission


def preupgrade_source_blocked(session, owner, key):
    query = accounting.historical_source_query(owner, key)
    return session.scalar(query.with_only_columns(ProviderOperation.id).limit(1)) is not None


def recorded_events(session, kind):
    return session.scalars(select(UsageEvent).where(UsageEvent.kind == kind)).all()


def preview(operator, owner, historical, settings):
    return recovery.preview_source(operator, owner.user_id, historical.project_id, historical.slot, settings)


def apply(operator, owner, historical, review, settings, confirmation=recovery.ACTION):
    return recovery.apply_source(operator, owner.user_id, historical.project_id, historical.slot,
                                 review["preview"], confirmation=confirmation, settings=settings)


def prepare(session, config, *, cache=None):
    owner = account(session)
    identifier, item_id = historical_operation(session, owner, config, cache=cache)
    return owner, session.get(ProviderOperation, identifier), item_id


def open_claim(session, project_id, job_id, config):
    reservation, = project_rows(session, AnalysisReservation, project_id)
    return authority.claim_phase(session, session.get(IngestionJob, job_id), reservation, "extraction", config, job_id)


def add_conflict(session, operation):
    assert accounting.settle_outcome(session, operation.id, "unavailable", response_status=404).decision == "conflict"


def test_one_new_bounded_attempt_preserves_history(db_session, recovery_database, operator_env, monkeypatch):
    client, config, _, publications = recovery_database
    owner, old, _ = prepare(db_session, config)
    project = draft(db_session, owner, first=ALIAS)
    earlier_budget, earlier_balance = budget_totals(db_session), balance(db_session, owner.user_id)
    historical_details = dict(old.provider_details)
    historical_reservation = db_session.get(AnalysisReservation, old.reservation_id)
    assert submit(client, owner, project).json()["code"] == "HISTORICAL_EXTRACTION_REVIEW"
    event_ids = db_session.scalars(select(UsageEvent.id)).all()
    review = preview(operator_env, owner, old, config)
    assert review["permitted"] and review["history"]["operations"][0]["outcome"]["certainty"] == "confirmed_ended"
    assert review["history"]["operations"][0]["outcome"]["actual_billed_cost_usd"] is None
    assert db_session.scalars(select(UsageEvent.id)).all() == event_ids
    result = apply(operator_env, owner, old, review, config)
    assert apply(operator_env, owner, old, review, config) == dict(result, replayed=True)
    assert len(recorded_events(db_session, recovery.GRANTED)) == 1
    assert budget_totals(db_session) == earlier_budget and balance(db_session, owner.user_id) == earlier_balance
    assert historical_reservation.state == "needs_reconciliation" and old.provider_details == historical_details

    response = submit(client, owner, project)
    assert response.status_code == 202
    job_id = response.json()["job_id"]
    assert submit(client, owner, project).json()["job_id"] == job_id
    assert submit(client, owner, draft(db_session, owner), key="competing-reservation").json()["code"] == "HISTORICAL_EXTRACTION_REVIEW"
    assert publications == [{"only_id": job_id}] * 2
    bound, = recorded_events(db_session, recovery.BOUND)
    assert bound.reference_id == result["authorization_id"] and bound.details["slot"] == "content_1"
    assert recorded_events(db_session, recovery.DISPATCHED) == []
    assert budget_totals(db_session) == earlier_budget

    with owner_scope(owner), authority.execution_scope(open_claim(db_session, project, job_id, config)):
        with pytest.raises(HTTPException) as not_allowed:
            accounting.admit(db_session, owner, project, "content_1", URL, "youtube", "semantic", settings=config, rate=False)
        assert not_allowed.value.failure.code == "UNSUPPORTED_OPERATION"
        with pytest.raises(HTTPException) as no_metadata:
            accounting.admit(db_session, owner, project, "content_1", URL, "youtube", "native_transcript", settings=config, rate=False)
        assert no_metadata.value.failure.code == "METADATA_PREFLIGHT_REQUIRED"

        metadata = accounting.begin_current(project, "content_1", URL, "youtube", "metadata")
        with pytest.raises(accounting.ExtractionSafetyError, match="duplicate"):
            accounting.claim(db_session, metadata, owner)
        assert accounting.finish_current(metadata, "completed", response_status=200, verified_duration=30)
        transcript = accounting.begin_current(project, "content_1", URL, "youtube", "native_transcript")
        assert accounting.finish_current(transcript, "completed", response_status=200)
        with pytest.raises(HTTPException) as duplicate:
            accounting.admit(db_session, owner, project, "content_1", URL, "youtube", "metadata", settings=config, rate=False)
        assert duplicate.value.failure.code == "EXTRACTION_ATTEMPT_LIMIT"
        config.youtube_metadata_enrichment_enabled = True
        config.youtube_api_key = "test-fixture"
        config.redis_url = "redis://localhost"
        monkeypatch.setattr(youtube_enrichment, "database_session", admitted_ingestion.database_session)
        monkeypatch.setattr(youtube_enrichment, "enforce_rate", lambda *_: pytest.fail("Recovery cannot authorize enrichment"))
        assert youtube_enrichment.enrich(project, URL, {}, config) == ({}, {})

    dispatched, = recorded_events(db_session, recovery.DISPATCHED)
    assert dispatched.reference_id == result["authorization_id"] and dispatched.details["operation_id"] == metadata
    operations = project_rows(db_session, ProviderOperation, project)
    assert {(row.slot, row.kind, row.state) for row in operations} == {
        ("content_1", "extraction_metadata", "completed"), ("content_1", "extraction", "completed"),
    }
    assert historical_reservation.state == "needs_reconciliation" and old.provider_details == historical_details


@pytest.mark.parametrize("change", ["unknown", "conflict", "generation", "deadline", "missing_outcome_event", "publication"])
def test_unverified_or_protected_history_cannot_authorize(db_session, recovery_database, operator_env, monkeypatch, change):
    _, config, _, _ = recovery_database
    with monkeypatch.context() as setup:
        if change == "missing_outcome_event":
            # Simulate historical storage from before trusted outcomes were recorded.
            setup.setattr(accounting, "record_confirmed_outcome", lambda *_args, **_kwargs: ProviderDecision("legacy", "recorded", True))
        owner, old, _ = prepare(db_session, config)
    reservation = db_session.get(AnalysisReservation, old.reservation_id)
    job = db_session.get(IngestionJob, reservation.job_id)
    if change == "unknown":
        old.state = "needs_reconciliation"
    elif change == "conflict":
        add_conflict(db_session, old)
    elif change == "generation":
        old.provider_details = dict(old.provider_details, execution_generation=None)
    elif change == "deadline":
        job.execution_deadline_at = None
    elif change == "publication":
        job.index_publication_digest = "a" * 64
    db_session.flush()
    review = preview(operator_env, owner, old, config)
    assert not review["permitted"] and "preview" not in review
    assert review["history"]["operations"][0]["reason"] is not None
    assert recorded_events(db_session, recovery.GRANTED) == []


def test_cache_hit_leaves_grant_unbound_and_worker_cannot_claim_it(db_session, recovery_database, operator_env):
    client, config, _, _ = recovery_database
    owner, old, item_id = prepare(db_session, config, cache="valid")
    apply(operator_env, owner, old, preview(operator_env, owner, old, config), config)
    project = draft(db_session, owner, first=ALIAS)
    credits = balance(db_session, owner.user_id)
    started = submit(client, owner, project)
    assert started.status_code == 202
    job_id = started.json()["job_id"]
    assert recorded_events(db_session, recovery.BOUND) == recorded_events(db_session, recovery.DISPATCHED) == []
    db_session.get(ContentItem, item_id).content_hash = "0" * 64
    add_conflict(db_session, old)
    db_session.flush()
    with pytest.raises(job_runtime.WorkerTaskFailedError, match="Analysis credit released"):
        ingestion_tasks.ingest_project_task.run(job_id)
    assert balance(db_session, owner.user_id) == credits
    assert project_rows(db_session, ProviderOperation, project) == []
    assert recorded_events(db_session, recovery.BOUND) == recorded_events(db_session, recovery.DISPATCHED) == []


@pytest.mark.parametrize("boundary", ["preview", "apply", "admission", "provider_admission"])
def test_changed_historical_evidence_invalidates_recovery(db_session, recovery_database, operator_env, boundary):
    client, config, _, _ = recovery_database
    owner, old, _ = prepare(db_session, config)
    review = preview(operator_env, owner, old, config)
    if boundary == "preview":
        add_conflict(db_session, old)
        with pytest.raises(OperatorDenied, match="STALE_PREVIEW"):
            apply(operator_env, owner, old, review, config)
        assert recorded_events(db_session, recovery.GRANTED) == []
        return
    apply(operator_env, owner, old, review, config)
    project = draft(db_session, owner)
    if boundary == "apply":
        add_conflict(db_session, old)
        assert submit(client, owner, project).json()["code"] == "HISTORICAL_EXTRACTION_REVIEW"
        assert recorded_events(db_session, recovery.BOUND) == []
        return
    started = submit(client, owner, project)
    assert started.status_code == 202
    with owner_scope(owner), authority.execution_scope(open_claim(db_session, project, started.json()["job_id"], config)):
        identifier = None
        if boundary == "provider_admission":
            identifier = accounting.admit(db_session, owner, project, "content_1", URL, "youtube", "metadata",
                                          settings=config, rate=False)
        add_conflict(db_session, old)
        with pytest.raises(HTTPException) as error:
            if identifier:
                accounting.claim(db_session, identifier, owner)
            else:
                accounting.begin_current(project, "content_1", URL, "youtube", "metadata")
        assert error.value.failure.code == "HISTORICAL_EXTRACTION_REVIEW"
        if identifier:
            assert db_session.get(ProviderOperation, identifier).state == "admitted"
        else:
            assert project_rows(db_session, ProviderOperation, project) == []
    assert recorded_events(db_session, recovery.DISPATCHED) == []


def test_owner_source_slot_and_preview_scope(db_session, recovery_database, operator_env):
    client, config, _, _ = recovery_database
    owner, old, _ = prepare(db_session, config)
    other = account(db_session)
    with pytest.raises(OperatorDenied, match="SOURCE_OWNER_UNVERIFIED"):
        preview(operator_env, other, old, config)
    review = preview(operator_env, owner, old, config)
    with pytest.raises(OperatorDenied, match="PREVIEW_SCOPE_MISMATCH"):
        apply(operator_env, owner, SimpleNamespace(project_id=old.project_id, slot="content_2"), review, config)
    apply(operator_env, owner, old, review, config)
    # A second exact history is independent of approval for the first source.
    historical_operation(db_session, owner, config, slot="content_2")
    assert submit(client, owner, draft(db_session, owner)).json()["code"] == "HISTORICAL_EXTRACTION_REVIEW"
    assert submit(client, owner, draft(db_session, owner, first=URL, second=ALIAS)).json()["code"] == "HISTORICAL_EXTRACTION_REVIEW"
    assert submit(client, other, draft(db_session, other)).status_code == 202
    assert recorded_events(db_session, recovery.BOUND) == []


def test_preview_administrator_revocation_expiry_and_confirmation(db_session, recovery_database, operator_env, monkeypatch):
    _, config, _, _ = recovery_database
    owner, old, _ = prepare(db_session, config)
    other = replace(operator_env, principal=owner)
    with pytest.raises(OperatorDenied, match="OPERATOR_AUTHORIZATION_REQUIRED"):
        preview(other, owner, old, config)
    review = preview(operator_env, owner, old, config)
    with pytest.raises(OperatorDenied, match="CONFIRMATION_REQUIRED"):
        apply(operator_env, owner, old, review, config, confirmation="incorrect")
    real_now = recovery.database_now
    with monkeypatch.context() as patch:
        patch.setattr(recovery, "database_now", lambda session: real_now(session) + timedelta(minutes=6))
        from app.services import operator_access
        patch.setattr(operator_access, "database_now", recovery.database_now)
        with pytest.raises(OperatorDenied, match="PREVIEW_EXPIRED"):
            apply(operator_env, owner, old, review, config)
    db_session.add(RevokedSession(id=operator_env.principal.session_id, user_id=operator_env.principal.user_id))
    with pytest.raises(OperatorDenied, match="OPERATOR_AUTHORIZATION_REQUIRED"):
        apply(operator_env, owner, old, review, config)
    assert recorded_events(db_session, recovery.GRANTED) == []


def test_binding_failure_rolls_back_credit_and_grant_claim(db_session, recovery_database, operator_env, monkeypatch):
    client, config, _, _ = recovery_database
    owner, old, _ = prepare(db_session, config)
    apply(operator_env, owner, old, preview(operator_env, owner, old, config), config)
    project = draft(db_session, owner)
    balance_before = balance(db_session, owner.user_id)
    original = recovery.bind_grant

    def fail_after_binding(*args):
        original(*args)
        raise RuntimeError("Synthetic failure after binding")

    with monkeypatch.context() as patch:
        patch.setattr(admitted_ingestion, "bind_grant", fail_after_binding)
        with pytest.raises(RuntimeError, match="after binding"):
            submit(client, owner, project)
    assert recorded_events(db_session, recovery.BOUND) == [] and len(recorded_events(db_session, recovery.GRANTED)) == 1
    assert balance(db_session, owner.user_id) == balance_before
    assert project_rows(db_session, IngestionJob, project) == [] and project_rows(db_session, AnalysisReservation, project) == []
    assert submit(client, owner, project).status_code == 202


def test_bound_recovery_preserves_only_the_existing_confirmed_pre_send_retry(db_session, recovery_database, operator_env):
    client, config, _, _ = recovery_database
    config.extraction_metadata_attempts_per_slot = 2
    owner, old, _ = prepare(db_session, config)
    apply(operator_env, owner, old, preview(operator_env, owner, old, config), config)
    project = draft(db_session, owner)
    started = submit(client, owner, project)
    assert started.status_code == 202
    with owner_scope(owner), authority.execution_scope(open_claim(db_session, project, started.json()["job_id"], config)):
        first = accounting.begin_current(project, "content_1", URL, "youtube", "metadata")
        assert accounting.finish_current(first, "safe_failure")
        second = accounting.begin_current(project, "content_1", URL, "youtube", "metadata")
        assert first != second and accounting.finish_current(second, "completed", response_status=200, verified_duration=30)
        with pytest.raises(HTTPException) as error:
            accounting.begin_current(project, "content_1", URL, "youtube", "metadata")
        assert error.value.failure.code == "EXTRACTION_ATTEMPT_LIMIT"
    original_dispatch, = recorded_events(db_session, recovery.DISPATCHED)
    assert original_dispatch.details["operation_id"] == first


def test_source_recovery_cannot_bypass_monetary_limits(db_session, recovery_database, operator_env):
    client, config, _, _ = recovery_database
    owner, old, _ = prepare(db_session, config)
    config.user_budget_usd = ".01"  # The original operation already reserved this ceiling.
    apply(operator_env, owner, old, preview(operator_env, owner, old, config), config)
    project = draft(db_session, owner)
    started = submit(client, owner, project)
    assert started.status_code == 202
    before = budget_totals(db_session)
    with owner_scope(owner), authority.execution_scope(open_claim(db_session, project, started.json()["job_id"], config)):
        with pytest.raises(HTTPException) as error:
            accounting.begin_current(project, "content_1", URL, "youtube", "metadata")
        assert error.value.failure.code == "EXTRACTION_BUDGET_EXHAUSTED"
    assert project_rows(db_session, ProviderOperation, project) == []
    assert recorded_events(db_session, recovery.DISPATCHED) == [] and budget_totals(db_session) == before


def test_private_recovery_cli_uses_hidden_prompts(db_session, recovery_database, operator_env, monkeypatch, capsys):
    _, config, _, _ = recovery_database
    owner, old, _ = prepare(db_session, config)
    answers = ["synthetic-administrator-session"]
    prompts = []

    def read_hidden(prompt):
        prompts.append(prompt)
        return answers.pop(0)

    monkeypatch.setattr(operator_cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(operator_cli.getpass, "getpass", read_hidden)
    monkeypatch.setattr(operator_cli.Operator, "authenticate", lambda _token: operator_env)
    monkeypatch.setattr(operator_cli, "get_settings", lambda: config)
    args = ["--owner", owner.user_id, "--project", old.project_id, "--slot", "content_1"]
    assert operator_cli.main(["source-preview", *args]) == 0
    signed_preview = json.loads(capsys.readouterr().out)["preview"]
    answers.extend(["synthetic-administrator-session", signed_preview])
    assert operator_cli.main(["source-apply", *args, "--confirm", recovery.ACTION]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["authorization_id"] and "preview" not in result
    assert prompts == ["Verified administrator access token: "] * 2 + ["Signed source recovery preview: "]


def verify_source_recovery_races(engine, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from datetime import UTC, datetime
    from threading import Barrier, Event

    from sqlalchemy.orm import Session

    from app.services import usage_reconciliation
    from app.services.operator_access import Operator
    from app.workers import dispatch_outbox
    from tests.integration.execution_race_cases import extraction_capacity_rows
    from tests.unit.test_bounded_extraction import settings

    @contextmanager
    def database():
        with Session(engine, expire_on_commit=False) as session, session.begin():
            yield session

    config = settings()
    with database() as session:
        capacity = extraction_capacity_rows(session)
        owner, old, _ = prepare(session, config)
        admin = account(session)
        session.get(AppUser, admin.user_id).role = "admin"
        first, second = draft(session, owner), draft(session, owner, first=ALIAS)

    with monkeypatch.context() as patch:
        for module in (admitted_ingestion, recovery, usage_reconciliation):
            patch.setattr(module, "database_session", database)
        patch.setattr(admitted_ingestion, "get_settings", lambda: config)
        patch.setattr(admitted_ingestion, "historical_source_blocked", preupgrade_source_blocked)
        patch.setattr(admitted_ingestion, "enforce_rate", lambda *_: None)
        published = []
        patch.setattr(dispatch_outbox, "dispatch", lambda *, only_id: published.append(only_id))

        operator = Operator(admin, int(datetime.now(UTC).timestamp()) + 900, b"synthetic-key-for-postgres-race" * 2, "fixture")
        previews = [preview(operator, owner, old, config) for _ in range(2)]
        start_apply = Barrier(2)

        def operator_apply(review):
            start_apply.wait(timeout=10)
            try:
                return apply(operator, owner, old, review, config)
            except OperatorDenied as exc:
                return str(exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(operator_apply, previews))
        grants = [outcome for outcome in outcomes if isinstance(outcome, dict)]
        assert len(grants) == 1 and "SOURCE_RECOVERY_ALREADY_AUTHORIZED" in outcomes

        passed_preflight = Barrier(2)
        patch.setattr(admitted_ingestion, "maintain_owner", lambda **_: passed_preflight.wait(timeout=10))

        def admit(project_id):
            with owner_scope(owner):
                try:
                    return admitted_ingestion.start(project_id, project_id)
                except HTTPException as exc:
                    return exc.failure.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(admit, (first, second)))
        winners = [outcome for outcome in outcomes if not isinstance(outcome, str)]
        assert len(winners) == 1 and "HISTORICAL_EXTRACTION_REVIEW" in outcomes
        winner = winners[0]
        assert published == [winner.job_id]
        with owner_scope(owner), database() as session:
            assert len(recorded_events(session, recovery.GRANTED)) == len(recorded_events(session, recovery.BOUND)) == 1
            assert balance(session, owner.user_id)["reserved"] == 2
            claim = open_claim(session, winner.project_id, winner.job_id, config)
            with authority.execution_scope(claim):
                operation = accounting.admit(session, owner, winner.project_id, "content_1", URL, "youtube", "metadata",
                                             settings=config, rate=False)

        wrote_conflict, ready_to_dispatch = Event(), Event()

        def conflicting_settlement():
            with database() as session:
                add_conflict(session, old)
                wrote_conflict.set()
                assert ready_to_dispatch.wait(timeout=10)

        def dispatch():
            assert wrote_conflict.wait(timeout=10)
            ready_to_dispatch.set()
            with owner_scope(owner), authority.execution_scope(claim), database() as session:
                with pytest.raises(HTTPException) as error:
                    accounting.claim(session, operation, owner)
                assert error.value.failure.code == "HISTORICAL_EXTRACTION_REVIEW"
                assert session.get(ProviderOperation, operation).state == "admitted"
                assert recorded_events(session, recovery.DISPATCHED) == []

        with ThreadPoolExecutor(max_workers=2) as pool:
            conflict, denied = pool.submit(conflicting_settlement), pool.submit(dispatch)
            conflict.result()
            denied.result()
        with database() as session:
            assert authority.invalidate_execution(session, claim)
        assert usage_reconciliation.reconcile_no_send_operation(operation, owner_user_id=owner.user_id).capacity_released
        with database() as session:
            assert extraction_capacity_rows(session) == capacity

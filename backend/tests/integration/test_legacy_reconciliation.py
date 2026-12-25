from datetime import UTC, datetime, timedelta
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.db.models.account import AnalysisReservation, BudgetAccount, DispatchOutbox, ProviderOperation, UsageEvent
from app.db.models.ingestion_job import IngestionJob
from app.db.models.project import Project
from app.db.repositories.job_repository import JobRepository
from app.db.repositories.content_item_repository import ContentItemRepository
from app.db.repositories.transcript_repository import TranscriptRepository
from app.db.repositories import storage_repository as storage
from app.extraction import accounting
from app.models.video import TranscriptSegment, VideoExtractionResult, VideoMetadata
from app.extraction.policy import input_url, source_key
from app.services import admitted_ingestion, legacy_reconciliation as legacy
from app.services import source_recovery as recovery
from app.services import execution_authority as authority
from app.services.account_usage import balance, event, reserve
from app.services.evidence_quality import validate_extraction
from app.services.project_service import _cache_hashes, has_reusable_extraction
from app.services.operator_access import OperatorDenied
from tests.integration.test_historical_source_admission import (
    ALIAS, URL, OTHER, admission, budget_totals, draft, historical_operation, owner_scope, submit,
)
from tests.unit.test_account_entitlements import account
from tests.unit.test_operator_credit import operator_env, preview as credit_preview, apply as credit_apply
from tests.integration.test_source_recovery import open_claim
from tests.unit.test_bounded_extraction import settings


def legacy_fixture(session, *, incomplete=False, owner=None):
    """Reproduce the original admission/start/finish transactions with pre-fencing rows."""
    owner = owner or account(session)
    project = draft(session, owner)
    with owner_scope(owner):
        reservation, _ = reserve(session, owner, project, str(uuid4()))
        job = JobRepository(session).create(project)
        reservation.job_id = job.id
        session.add_all([
            DispatchOutbox(id=job.id, reservation_id=reservation.id, argument=job.id,
                           task_name="creatorlens.ingest_project", state="claimed", attempts=1),
            DispatchOutbox(id=f"index:{job.id}", reservation_id=reservation.id, argument=job.id,
                           task_name="creatorlens.index_project", state="closed", attempts=1),
        ])
        rows = []
        for slot, url in (("content_1", URL), ("content_2", OTHER)):
            key = source_key(owner.user_id, url)
            for kind, operation in (("extraction_metadata", "metadata"), ("extraction", "native_transcript")):
                row = ProviderOperation(
                    id=str(uuid4()), reservation_id=reservation.id, project_id=project, user_id=owner.user_id,
                    slot=slot, kind=kind, attempt=1, state="admitted", ceiling_usd=Decimal(".05"),
                    reserved_quantity=1, operation_key=sha256(f"{reservation.id}:{slot}:{kind}:1:{key}".encode()).hexdigest(),
                    provider_details={"provider": "supadata", "operation": operation, "platform": "youtube",
                                      "source_key": key, "admission_policy": "bounded-account-independent-1.0.0",
                                      "cost_status": "pricing_unavailable", "actual_billed_cost_usd": None},
                )
                session.add(row)
                session.flush()
                event(session, owner.user_id, "extraction_admitted", row.id,
                      {"provider": "supadata", "operation": operation, "slot": slot, "attempt": 1})
                row.state = "running"
                event(session, owner.user_id, "extraction_started", row.id)
                row.state = "completed"
                row.provider_details = dict(row.provider_details, settlement="completed", response_status=200,
                                            finished_at=datetime.now(UTC).isoformat(), provider_request_id=None)
                if not incomplete:
                    event(session, owner.user_id, "extraction_completed", row.id,
                          {"provider": "supadata", "operation": operation, "response_status": 200})
                rows.append(row)
            duration, count = (130, 49) if slot == "content_1" else (216, 118)
            result = validate_extraction(VideoExtractionResult(
                metadata=VideoMetadata(platform="youtube", slot=slot, url=url, duration_seconds=duration,
                    extraction_status="partial", transcript_source="supadata_platform_captions",
                    transcript_evidence={"extracted_at": (datetime.now(UTC)-timedelta(hours=187)).isoformat(),
                                         "provenance": {"extraction_policy": "bounded-native-1.1.0"}}),
                transcript_segments=[TranscriptSegment(segment_index=i, start_time=i, end_time=i+1,
                                                       text="Synthetic stored evidence") for i in range(count)],
            ))
            # Keep this pre-fencing fixture in its caller's transaction on PostgreSQL too.
            item, _ = storage._write_metadata(session, project, result.metadata, slot, url)
            TranscriptRepository(session).replace(project_id=project, content_item_id=item.id, platform="youtube",
                                                  slot=slot, segments=result.transcript_segments)
            ContentItemRepository(session).update_transcript_state(item.id, available=True, count=count)
            content, metadata, transcript = _cache_hashes(result)
            ContentItemRepository(session).set_cache_identity(item.id, content_hash=content,
                                                             metadata_hash=metadata, transcript_hash=transcript)
        for identifier in (owner.user_id, "global"):
            session.get(BudgetAccount, identifier).reserved_usd += Decimal(".20")
        JobRepository(session).fail(job.id, error_code="NEEDS_RECONCILIATION", error_message="Historical failure")
        reservation.state = "needs_reconciliation"
        session.flush()
    return owner, project, reservation, job, rows


@pytest.fixture
def environment(admission, monkeypatch):
    monkeypatch.setattr(legacy, "database_session", admitted_ingestion.database_session)
    return admission


def approve(operator, owner, reservation):
    review = legacy.preview_legacy(operator, owner.user_id, reservation.id)
    assert review["eligible"], review
    return review, legacy.apply_legacy(operator, owner.user_id, reservation.id, review["preview"], confirmation=legacy.ACTION)


def test_exact_legacy_closure_then_separate_credit_release(db_session, environment, operator_env):
    client, _, _, _ = environment
    owner, project, reservation, job, operations = legacy_fixture(db_session)
    next_project = draft(db_session, owner, ALIAS)
    assert submit(client, owner, next_project).json()["code"] == "HISTORICAL_EXTRACTION_REVIEW"
    old_balance, old_money = balance(db_session, owner.user_id), budget_totals(db_session)
    history = [dict(row.provider_details) for row in operations]
    from app.workers import ingestion_tasks, indexing_tasks
    assert ingestion_tasks.ingest_project_task.run(job.id) == {"status": "FAILED"}
    assert indexing_tasks.index_project_task.run(job.id) == {"status": "FAILED"}
    review, resolution = approve(operator_env, owner, reservation)
    assert len(review["evidence"]["operations"]) == 4 and resolution["credit_delta"] == 0
    assert balance(db_session, owner.user_id) == old_balance and budget_totals(db_session) == old_money
    assert [row.provider_details for row in operations] == history
    assert job.status == "FAILED" and job.execution_generation == 0 and job.execution_deadline_at is None
    with owner_scope(owner), authority.execution_scope(authority.ExecutionClaim(
        job.id, project, reservation.id, owner.user_id, "extraction", 0,
    )), pytest.raises(authority.ExecutionRejected):
        authority.fence(db_session, authority.current_execution.get(), "source_snapshot")
    assert legacy.apply_legacy(operator_env, owner.user_id, reservation.id, review["preview"], confirmation=legacy.ACTION)["replayed"]
    credit = credit_preview(operator_env, reservation)
    assert credit["permitted"] and credit["state"]["remaining_exposure"] == "actual_cost_unconfirmed"
    assert credit_apply(operator_env, reservation, credit["preview"])["credit_delta"] == 1
    assert credit_apply(operator_env, reservation, credit["preview"])["credit_delta"] == 0
    assert legacy.recorded_closure(db_session, reservation, job, db_session.get(legacy.Project, project)) is not None
    response = submit(client, owner, next_project)
    assert response.status_code == 202
    assert budget_totals(db_session) == old_money and [row.provider_details for row in operations] == history
    assert len(db_session.scalars(select(UsageEvent).where(UsageEvent.kind == legacy.AUDIT)).all()) == 1


@pytest.mark.parametrize("problem", ["missing", "reservation_event", "duplicate_event", "uncertain", "conflict", "owner", "source", "chronology", "outbox", "active"])
def test_legacy_evidence_rejects_uncertainty(db_session, environment, operator_env, monkeypatch, problem):
    _, _, _, _ = environment
    with monkeypatch.context() as patch:
        if problem == "reservation_event":
            patch.setattr("app.services.account_usage.event", lambda *args: None)
        owner, project, reservation, job, operations = legacy_fixture(db_session, incomplete=problem == "missing")
    first = operations[0]
    if problem == "duplicate_event":
        db_session.add(UsageEvent(id=str(uuid4()), user_id=owner.user_id, event_key="synthetic-duplicate",
                                 kind="extraction_started", reference_id=first.id, details={}))
    elif problem == "uncertain":
        first.state = "needs_reconciliation"
    elif problem == "conflict":
        assert accounting.settle_outcome(db_session, first.id, "unavailable", response_status=404).decision == "conflict"
    elif problem == "owner":
        first.user_id = account(db_session).user_id
    elif problem == "source":
        first.provider_details = dict(first.provider_details, source_key="wrong")
    elif problem == "chronology":
        first.provider_details = dict(first.provider_details, finished_at=(datetime.now(UTC)-timedelta(days=1)).isoformat())
    elif problem == "outbox":
        db_session.get(DispatchOutbox, job.id).state = "pending"
    elif problem == "active":
        job.status = "EXTRACTING_METADATA"
    db_session.flush()
    review = legacy.preview_legacy(operator_env, owner.user_id, reservation.id)
    assert not review["eligible"] and "preview" not in review


def test_changed_preview_and_later_conflict_block_admission(db_session, environment, operator_env):
    client, _, _, _ = environment
    owner, _, reservation, _, operations = legacy_fixture(db_session)
    review = legacy.preview_legacy(operator_env, owner.user_id, reservation.id)
    operations[0].provider_details = dict(operations[0].provider_details, latency_ms=1)
    db_session.flush()
    with pytest.raises(OperatorDenied, match="STALE_PREVIEW"):
        legacy.apply_legacy(operator_env, owner.user_id, reservation.id, review["preview"], confirmation=legacy.ACTION)
    approve(operator_env, owner, reservation)
    assert accounting.settle_outcome(db_session, operations[0].id, "unavailable", response_status=404).decision == "conflict"
    assert submit(client, owner, draft(db_session, owner)).json()["code"] == "HISTORICAL_EXTRACTION_REVIEW"


def test_legacy_apply_rollback(db_session, environment, operator_env, monkeypatch):
    owner, _, reservation, _, _ = legacy_fixture(db_session)
    review = legacy.preview_legacy(operator_env, owner.user_id, reservation.id)
    original = legacy.event

    def fail_after_event(*args):
        original(*args)
        raise RuntimeError("Simulated audit commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(legacy, "event", fail_after_event)
        with pytest.raises(RuntimeError, match="audit commit"):
            legacy.apply_legacy(operator_env, owner.user_id, reservation.id, review["preview"], confirmation=legacy.ACTION)
    assert db_session.scalars(select(UsageEvent).where(UsageEvent.kind == legacy.AUDIT)).all() == []
    assert balance(db_session, owner.user_id)["reserved"] == 1
    approve(operator_env, owner, reservation)


@pytest.mark.parametrize("retained_publication", [False, True])
def test_modern_closed_failures_need_no_operator(db_session, environment, retained_publication):
    client, config, _, _ = environment
    owner = account(db_session)
    identifier, _ = historical_operation(db_session, owner, config)
    old = db_session.get(AnalysisReservation, db_session.get(ProviderOperation, identifier).reservation_id)
    job = db_session.get(IngestionJob, old.job_id)
    if retained_publication:
        job.index_publication_digest = sha256(b"retained-publication-control").hexdigest()
        db_session.flush()
    assert submit(client, owner, draft(db_session, owner, ALIAS)).status_code == 202
    if retained_publication:
        assert job.index_publication_digest == sha256(b"retained-publication-control").hexdigest()
        assert recovery._execution_evidence(db_session, old, owner.user_id)[3] == "historical_publication_protected"
    assert db_session.scalars(select(UsageEvent).where(UsageEvent.kind.in_((legacy.AUDIT, recovery.GRANTED)))).all() == []


def test_completed_provider_with_active_execution_remains_blocked(db_session, environment):
    client, config, _, _ = environment
    owner = account(db_session)
    identifier, _ = historical_operation(db_session, owner, config)
    old = db_session.get(ProviderOperation, identifier)
    reservation = db_session.get(AnalysisReservation, old.reservation_id)
    job = db_session.get(IngestionJob, reservation.job_id)
    job.status = "EXTRACTING_METADATA"
    job.lease_expires_at = job.execution_deadline_at
    db_session.flush()
    assert submit(client, owner, draft(db_session, owner, ALIAS)).json()["code"] == "HISTORICAL_EXTRACTION_REVIEW"


def test_legacy_conflict_between_admission_and_dispatch(db_session, environment, operator_env):
    client, config, _, _ = environment
    owner, _, reservation, _, operations = legacy_fixture(db_session)
    approve(operator_env, owner, reservation)
    project = draft(db_session, owner)
    started = submit(client, owner, project)
    assert started.status_code == 202
    with owner_scope(owner), authority.execution_scope(open_claim(db_session, project, started.json()["job_id"], config)):
        identifier = accounting.admit(db_session, owner, project, "content_1", URL, "youtube", "metadata", settings=config, rate=False)
        assert accounting.settle_outcome(db_session, operations[0].id, "unavailable", response_status=404).decision == "conflict"
        with pytest.raises(accounting.OperationalHTTPError) as error:
            accounting.claim(db_session, identifier, owner)
        assert error.value.failure.code == "HISTORICAL_EXTRACTION_REVIEW"
        assert db_session.get(ProviderOperation, identifier).state == "admitted"


def test_legacy_operator_identity_expiry_and_target(db_session, environment, operator_env, monkeypatch):
    owner, _, reservation, _, _ = legacy_fixture(db_session)
    with pytest.raises(OperatorDenied, match="OPERATOR_AUTHORIZATION_REQUIRED"):
        legacy.preview_legacy(replace(operator_env, principal=owner), owner.user_id, reservation.id)
    review = legacy.preview_legacy(operator_env, owner.user_id, reservation.id)
    with pytest.raises(OperatorDenied, match="PREVIEW_SCOPE_MISMATCH"):
        legacy.apply_legacy(operator_env, owner.user_id, str(uuid4()), review["preview"], confirmation=legacy.ACTION)
    from app.services import operator_access
    now = operator_access.database_now
    monkeypatch.setattr(operator_access, "database_now", lambda session: now(session)+timedelta(minutes=6))
    with pytest.raises(OperatorDenied, match="PREVIEW_EXPIRED"):
        legacy.apply_legacy(operator_env, owner.user_id, reservation.id, review["preview"], confirmation=legacy.ACTION)


def test_legacy_cli_uses_private_hidden_confirmation(db_session, environment, operator_env, monkeypatch, capsys):
    import json
    from app import operator_cli

    owner, _, reservation, _, _ = legacy_fixture(db_session)
    answers, prompts = ["synthetic-admin-session"], []

    def hidden(prompt):
        prompts.append(prompt)
        return answers.pop(0)

    monkeypatch.setattr(operator_cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(operator_cli.getpass, "getpass", hidden)
    monkeypatch.setattr(operator_cli.Operator, "authenticate", lambda _: operator_env)
    args = ["--owner", owner.user_id, "--reservation", reservation.id]
    assert operator_cli.main(["legacy-preview", *args]) == 0
    review = json.loads(capsys.readouterr().out)
    answers.extend(["synthetic-admin-session", review["preview"]])
    assert operator_cli.main(["legacy-apply", *args, "--confirm", legacy.ACTION]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["audit_id"] and result["credit_delta"] == 0 and "preview" not in result
    assert prompts == ["Verified administrator access token: "] * 2 + ["Signed legacy closure preview: "]


def assert_legacy_race_cache_miss(session, owner, project_id, historical_project_id, config):
    """Stored evidence must reach the real validator and remain expired in this race."""
    project = session.get(Project, project_id)
    with owner_scope(owner):
        for slot in ("content_1", "content_2"):
            platform = getattr(project, slot + "_platform")
            canonical = input_url(getattr(project, slot + "_url"), platform, config)
            cached = storage.read_cached_extraction(session, canonical)
            assert cached is not None and cached["source_project_id"] == historical_project_id
            assert not has_reusable_extraction(session, canonical, platform, config), f"Unexpected valid cache for {slot}"
            captured = datetime.fromisoformat(cached["metadata"]["transcript_evidence"]["extracted_at"])
            assert (datetime.now(UTC) - captured).total_seconds() > config.evidence_cache_max_age_seconds


def test_legacy_race_settings_reach_expired_cache_validation(db_session):
    config = settings()
    owner, historical_project, reservation, _, _ = legacy_fixture(db_session)
    project_id = draft(db_session, owner, ALIAS)
    money_before = budget_totals(db_session)
    assert_legacy_race_cache_miss(db_session, owner, project_id, historical_project, config)
    with owner_scope(owner), pytest.raises(accounting.OperationalHTTPError) as error:
        admitted_ingestion._validate_sources(db_session, db_session.get(Project, project_id), owner.user_id, config)
    assert error.value.failure.code == "HISTORICAL_EXTRACTION_REVIEW"
    assert reservation.state == "needs_reconciliation" and balance(db_session, owner.user_id)["reserved"] == 1
    assert budget_totals(db_session) == money_before
    assert db_session.scalar(select(IngestionJob.id).where(IngestionJob.project_id == project_id)) is None


def test_shared_race_settings_accept_compatible_cache(db_session, environment):
    from app.core.config import Settings

    config = settings()
    owner = account(db_session)
    historical_operation(db_session, owner, config, cache="valid")
    with owner_scope(owner):
        assert has_reusable_extraction(db_session, URL, "youtube", config)
    assert config.evidence_cache_max_age_seconds == Settings.model_fields["evidence_cache_max_age_seconds"].default == 86400


def verify_legacy_reconciliation_races(engine, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Barrier, Event
    from sqlalchemy.orm import Session
    from app.db.models.account import AppUser
    from app.services.operator_access import Operator
    from app.workers import dispatch_outbox
    from app.services import provider_admission

    @contextmanager
    def database():
        with Session(engine, expire_on_commit=False) as session, session.begin():
            yield session

    config = settings()
    with monkeypatch.context() as patch:
        for module in (legacy, admitted_ingestion, storage):
            patch.setattr(module, "database_session", database)
        patch.setattr(admitted_ingestion, "get_settings", lambda: config)
        patch.setattr(admitted_ingestion, "enforce_rate", lambda *_: None)
        patch.setattr(admitted_ingestion, "maintain_owner", lambda **_: None)
        patch.setattr(dispatch_outbox, "dispatch", lambda **_: 0)
        patch.setattr(provider_admission, "paid_configuration", lambda *_: Decimal(".05"))
        with database() as session:
            owner, historical_project, reservation, _, operations = legacy_fixture(session)
            admin = account(session)
            session.get(AppUser, admin.user_id).role = "admin"
            project = draft(session, owner, ALIAS)
            assert_legacy_race_cache_miss(session, owner, project, historical_project, config)
            initial_budgets = budget_totals(session)
            historical_details = [dict(row.provider_details) for row in operations]
        operator = Operator(admin, int(datetime.now(UTC).timestamp())+900, b"postgres-legacy-key"*3, "fixture")
        review = legacy.preview_legacy(operator, owner.user_id, reservation.id)
        start = Barrier(3)

        def resolve():
            start.wait(timeout=10)
            return legacy.apply_legacy(operator, owner.user_id, reservation.id, review["preview"], confirmation=legacy.ACTION)

        def admit():
            start.wait(timeout=10)
            with owner_scope(owner):
                try:
                    return admitted_ingestion.start(project, "legacy-race-admission")
                except accounting.OperationalHTTPError as exc:
                    assert exc.failure.code == "HISTORICAL_EXTRACTION_REVIEW"
                    return None

        with ThreadPoolExecutor(max_workers=3) as pool:
            left, right, admitted = pool.submit(resolve), pool.submit(resolve), pool.submit(admit)
            first, second, admission_result = left.result(), right.result(), admitted.result()
        assert first["audit_id"] == second["audit_id"] and sorted([first["replayed"], second["replayed"]]) == [False, True]
        with owner_scope(owner):
            admission_result = admitted_ingestion.start(project, "legacy-race-admission")
        with owner_scope(owner), database() as session:
            assert budget_totals(session) == initial_budgets
            assert [session.get(ProviderOperation, row.id).provider_details for row in operations] == historical_details
            claim = open_claim(session, project, admission_result.job_id, config)
            with authority.execution_scope(claim):
                identifier = accounting.admit(session, owner, project, "content_1", URL, "youtube", "metadata", settings=config, rate=False)
            expected_budgets = dict(initial_budgets)
            for key in (owner.user_id, "global"):
                expected_budgets[key] += Decimal(config.provider_operation_ceiling_usd)
            assert budget_totals(session) == expected_budgets
        changed = Event()

        def conflict():
            with database() as session:
                assert accounting.settle_outcome(session, operations[0].id, "unavailable", response_status=404).decision == "conflict"
            changed.set()

        def dispatch():
            assert changed.wait(timeout=10)
            with owner_scope(owner), authority.execution_scope(claim), database() as session:
                with pytest.raises(accounting.OperationalHTTPError) as error:
                    accounting.claim(session, identifier, owner)
                assert error.value.failure.code == "HISTORICAL_EXTRACTION_REVIEW"

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.submit(conflict), pool.submit(dispatch)
            a.result()
            b.result()
        with database() as session:
            assert session.get(ProviderOperation, identifier).state == "admitted"
            assert balance(session, owner.user_id)["reserved"] == 2
            assert authority.invalidate_execution(session, claim)
        from app.services import usage_reconciliation
        patch.setattr(usage_reconciliation, "database_session", database)
        assert usage_reconciliation.reconcile_no_send_operation(identifier, owner_user_id=owner.user_id).capacity_released
        with database() as session:
            assert budget_totals(session) == expected_budgets
            assert balance(session, owner.user_id)["reserved"] == 2

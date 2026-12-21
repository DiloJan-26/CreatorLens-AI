"""Exact-owner lifecycle and accounting checks against isolated SQL."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select

from app.core.access import current_principal
from app.db.models.account import AnalysisReservation, DispatchOutbox, ProviderOperation, UsageEvent
from app.db.models.project import Project
from app.db.models.extraction_receipt import ExtractionReceipt
from app.db.repositories import storage_repository as storage
from app.db.repositories.job_repository import JobRepository
from app.extraction import accounting
from app.schemas.ingestion import IngestionJobStatus as Status
from app.services import account_usage, admitted_ingestion, analysis_lifecycle as lifecycle, execution_authority as authority
from app.services import usage_reconciliation as financial
from app.services import execution_recovery
from app.workers import job_runtime, owned_execution
from tests.extraction_receipt_fixtures import owned_chunk, persist_slot
from tests.unit.test_account_entitlements import account, project
from tests.unit.test_bounded_extraction import OTHER, URL, admit, owned, unclaimed
from tests.unit.test_financial_reconciliation import _budgets
from tests.unit.test_operator_credit import apply, incident, operator_env, preview, private


@pytest.fixture
def transactions(db_session, monkeypatch):
    @contextmanager
    def transaction():
        with db_session.begin_nested():
            yield db_session

    for module in (lifecycle, financial):
        monkeypatch.setattr(module, "database_session", transaction)
    return transaction


def _finish_failed(session, job, code="NEEDS_RECONCILIATION"):
    JobRepository(session).fail(job.id, error_code=code, error_message="Synthetic failure")
    job.lease_expires_at = None
    session.flush()


def _workspace(session, visibility="active", *, limit=20, offset=0):
    return lifecycle.list_workspace(session, visibility=visibility, limit=limit, offset=offset)


def test_queued_cancellation_fences_claim_and_releases_one_credit(db_session, unclaimed, transactions):
    principal, project_id, reservation, job, settings = unclaimed
    assert _workspace(db_session)[0]["analysis"].cancel_eligible
    result = lifecycle.cancel_analysis(project_id, job.id)
    assert (result.cancellation_applied, result.financial_state_verified, result.terminal_reason) == (True, True, "cancelled")
    assert (result.job_id, result.reservation_id, result.credit_disposition) == (job.id, reservation.id, "released")
    assert (job.status, job.execution_generation, job.lease_expires_at) == ("FAILED", 1, None)
    assert db_session.get(DispatchOutbox, job.id).state == "closed"
    assert db_session.scalar(select(ProviderOperation.id)) is None
    completed = job.completed_at
    assert not lifecycle.cancel_analysis(project_id, job.id).cancellation_applied
    assert job.completed_at == completed
    assert account_usage.balance(db_session, principal.user_id) == dict(granted=5, completed=0, reserved=0, available=5)
    releases = db_session.scalars(select(UsageEvent.id).where(UsageEvent.kind == "analysis_failed")).all()
    assert len(releases) == 1
    with pytest.raises(authority.ExecutionRejected):
        authority.claim_phase(db_session, job, reservation, "extraction", settings, job.id)


@pytest.mark.parametrize("operation_state", ["admitted", "running", "completed"])
def test_cancellation_respects_provider_dispatch_and_late_evidence(
    db_session, owned, transactions, operation_state,
):
    principal, project_id, reservation, job, _ = owned
    claim = authority.current_execution.get()
    identifier = admit(db_session, owned)
    if operation_state != "admitted":
        accounting.claim(db_session, identifier, principal)
    if operation_state == "completed":
        assert accounting.finish(db_session, identifier, "completed", response_status=200, verified_duration=20)
    ceilings = _budgets(db_session)
    result = lifecycle.cancel_analysis(project_id, job.id)
    op = db_session.get(ProviderOperation, identifier)
    assert op.reserved_quantity == 1
    assert _budgets(db_session) == ceilings
    assert db_session.get(DispatchOutbox, job.id).state == "claimed"
    if operation_state == "admitted":
        assert (op.state, result.credit_disposition) == ("safe_failure", "released")
        assert op.provider_details["cost_status"] == "known_no_request_sent"
    elif operation_state == "completed":
        assert op.state == "completed"
        assert result.credit_disposition == "released" and not result.reconciliation_required
    else:
        assert op.state == operation_state
        assert result.credit_disposition == "held" and result.reconciliation_required
    with pytest.raises(authority.ExecutionRejected):
        authority.fence(db_session, claim, "source_snapshot")
    with pytest.raises(authority.ExecutionRejected) as exc:
        admit(db_session, owned, slot="content_2")
    assert exc.value.failure.code == "STALE_EXECUTION"
    with pytest.raises(authority.ExecutionRejected):
        accounting.claim(db_session, identifier, principal)
    if operation_state == "running":
        decision = accounting.settle_outcome(db_session, identifier, "completed", response_status=200,
                                             verified_duration=20, require_live_result=True)
        assert decision.changed and not decision.response_accepted
        assert op.state == "completed" and op.provider_details["response_status"] == 200
        assert reservation.state in account_usage.ACTIVE_STATES and _budgets(db_session) == ceilings


@pytest.mark.parametrize(("status", "index_state"), [
    (Status.EXTRACTING_TRANSCRIPT, None), (Status.CHUNKING, None),
    (Status.CHUNKING, "pending"), (Status.EMBEDDING, "claimed"), (Status.INDEXING, "claimed"),
])
def test_cancel_extraction_or_index_authority_preserves_published_result(
    db_session, owned, transactions, status, index_state,
):
    principal, project_id, reservation, job, _ = owned
    job.status = status
    project_row = db_session.get(Project, project_id)
    project_row.status = "ready"
    if index_state is not None:
        job.extraction_generation = 1
        job.execution_generation = 2
        if index_state == "pending":
            job.retry_count = 1
            job.lease_expires_at = None
        db_session.add(DispatchOutbox(id=f"index:{job.id}", task_name="creatorlens.index_project",
                                      reservation_id=reservation.id, argument=job.id, state=index_state))
    before = job.execution_generation
    db_session.flush()
    stale = authority.ExecutionClaim(job.id, project_id, reservation.id, principal.user_id,
                                     "index" if index_state else "extraction", before, job.extraction_generation)
    assert lifecycle.cancel_analysis(project_id, job.id).cancellation_applied
    assert project_row.status == "ready"
    assert (job.status, job.execution_generation, job.lease_expires_at) == ("FAILED", before + 1, None)
    if index_state:
        row = db_session.get(DispatchOutbox, f"index:{job.id}")
        assert row.state == ("closed" if index_state == "pending" else "claimed")
    with pytest.raises(authority.ExecutionRejected) as rejected:
        authority.fence(db_session, stale, "index_publication")
    assert rejected.value.failure.code == "STALE_EXECUTION"


def test_cancel_verified_recovery_preserves_index_and_rejects_late_operations(
    db_session, owned, transactions, monkeypatch,
):
    _, project_id, reservation, job, settings = owned
    for module in (storage, execution_recovery, job_runtime, owned_execution):
        monkeypatch.setattr(module, "database_session", transactions)
    monkeypatch.setattr("app.workers.dispatch_outbox.dispatch", lambda **_: 1)
    persist_slot(project_id, "content_1")
    persist_slot(project_id, "content_2")
    owned_execution.queue_index(reservation.id, job.id)
    live = authority.claim_phase(db_session, job, reservation, "index", settings, f"index:{job.id}")
    chunk = owned_chunk(live)
    with authority.execution_scope(live):
        assert storage.publish_rag_index(project_id, [chunk], [])
    digest = job.index_publication_digest
    assert digest
    job.lease_expires_at = authority.database_now(db_session) - timedelta(microseconds=1)
    db_session.flush()
    assert execution_recovery.recover_job(job.id, settings=settings).action == "index_requeued"
    cancelled = lifecycle.cancel_analysis(project_id, job.id)
    assert cancelled.cancellation_applied and cancelled.credit_disposition == "held"
    assert cancelled.reconciliation_required and cancelled.financial_state_verified
    assert reservation.state == "processing"
    assert account_usage.balance(db_session, reservation.user_id)["reserved"] == 1
    assert financial.reconcile_failed_reservation(
        reservation.id, owner_user_id=reservation.user_id,
    ).reason == "publication_or_completion_protected"
    assert execution_recovery.recover_job(job.id, settings=settings).action == "unchanged"
    assert db_session.get(DispatchOutbox, live.outbox_id).state == "closed"
    assert job.index_publication_digest == digest
    assert storage.get_rag_chunks(project_id) == [chunk.model_dump()]
    for slot in ("content_1", "content_2"):
        assert db_session.get(ExtractionReceipt, (job.id, slot)).execution_generation == live.extraction_generation
    with pytest.raises(authority.ExecutionRejected) as rejected:
        persist_slot(project_id)
    assert rejected.value.failure.code == "STALE_EXECUTION"
    with authority.execution_scope(live):
        with pytest.raises(authority.ExecutionRejected) as rejected:
            storage.publish_rag_index(project_id, [chunk], [chunk.model_dump()])
        assert rejected.value.failure.code == "STALE_EXECUTION"
        with pytest.raises(HTTPException) as terminal:
            job_runtime.complete_indexed_job(job.id, project_id, Status.PARTIAL_READY)
    assert terminal.value.status_code == 409


@pytest.mark.parametrize("publish_first", [True, False])
def test_cancel_index_settlement_follows_committed_publication(
    db_session, owned, transactions, offline_vector_index, monkeypatch, publish_first,
):
    from qdrant_client.models import Distance, PointStruct, VectorParams
    from app.db.repositories.extraction_receipt_repository import verify_receipts, verified_publication_digest

    principal, project_id, reservation, job, settings = owned
    for module in (storage, authority, job_runtime, owned_execution):
        monkeypatch.setattr(module, "database_session", transactions)
    monkeypatch.setattr("app.workers.dispatch_outbox.dispatch", lambda **_: 1)
    for slot in ("content_1", "content_2"):
        persist_slot(project_id, slot)
    owned_execution.queue_index(reservation.id, job.id)
    live = authority.claim_phase(db_session, job, reservation, "index", settings, f"index:{job.id}")
    chunk = owned_chunk(live)
    stale_chunk = owned_chunk(replace(live, generation=live.generation - 1))
    client = offline_vector_index.client
    # Remote artifacts from current and superseded generations alone cannot
    # establish a SQL-authoritative publication or consume an analysis credit.
    client.create_collection("cancel_staged", vectors_config=VectorParams(size=2, distance=Distance.COSINE))
    client.upsert("cancel_staged", [
        PointStruct(id=row.qdrant_point_id, vector=[0.3, 0.4], payload=row.model_dump())
        for row in (chunk, stale_chunk)
    ])
    money = _budgets(db_session)
    with authority.execution_scope(live):
        if publish_first:
            assert storage.publish_rag_index(project_id, [chunk], [])
            accepted = verify_receipts(db_session, live, db_session.get(Project, project_id), "cancellation_fixture")
            assert job.index_publication_digest == verified_publication_digest(
                db_session, live, accepted, "cancellation_fixture",
            )
        else:
            assert storage.get_rag_chunks(project_id) == [] and job.index_publication_digest is None
        digest = job.index_publication_digest
        result = lifecycle.cancel_analysis(project_id, job.id)
        assert result.cancellation_applied and result.financial_state_verified
        assert (result.credit_disposition, result.reconciliation_required) == (
            "held" if publish_first else "released", publish_first,
        )
        assert (reservation.state, job.status, job.execution_generation, job.lease_expires_at) == (
            "processing" if publish_first else "failed", "FAILED", 3, None,
        )
        for execution, candidate in ((live, chunk), (replace(live, generation=1), stale_chunk)):
            with authority.execution_scope(execution), pytest.raises(authority.ExecutionRejected) as rejected:
                storage.publish_rag_index(project_id, [candidate], storage.get_rag_chunks(project_id))
            assert rejected.value.failure.code == "STALE_EXECUTION"
        with pytest.raises(HTTPException) as terminal:
            job_runtime.complete_indexed_job(job.id, project_id, Status.PARTIAL_READY)
        assert terminal.value.status_code == 409
    for _ in range(2):
        settled = financial.reconcile_failed_reservation(reservation.id, owner_user_id=principal.user_id)
        assert (settled.reason, settled.changed, settled.credits_released) == (
            "publication_or_completion_protected" if publish_first else "already_closed", False, 0,
        )
    assert not lifecycle.cancel_analysis(project_id, job.id).cancellation_applied
    balance = account_usage.balance(db_session, principal.user_id)
    assert (balance["reserved"], balance["completed"]) == (int(publish_first), 0)
    assert job.index_publication_digest == digest
    assert storage.get_rag_chunks(project_id) == ([chunk.model_dump()] if publish_first else [])
    assert len(client.retrieve("cancel_staged", [chunk.qdrant_point_id, stale_chunk.qdrant_point_id])) == 2
    assert _budgets(db_session) == money
    assert db_session.scalar(select(ProviderOperation.id)) is None
    terminal_events = db_session.scalars(select(UsageEvent.kind).where(
        UsageEvent.reference_id == reservation.id,
        UsageEvent.kind.in_(("analysis_failed", "analysis_completed")),
    )).all()
    assert terminal_events == ([] if publish_first else ["analysis_failed"])


@pytest.mark.parametrize("state", [Status.READY, Status.PARTIAL_READY, Status.FAILED])
def test_cancellation_preserves_terminal_winner(db_session, unclaimed, transactions, state):
    _, project_id, reservation, job, _ = unclaimed
    _finish_failed(db_session, job)
    job.status = state
    if state != Status.FAILED:
        job.error_code = None
        account_usage.settle(db_session, reservation.id, "completed", completion_mode="deterministic")
    db_session.flush()
    before = authority._utc(job.completed_at), job.error_code, job.execution_generation, reservation.state
    response = lifecycle.cancel_analysis(project_id, job.id)
    assert not response.cancellation_applied and response.job_status == state
    assert (authority._utc(job.completed_at), job.error_code, job.execution_generation, reservation.state) == before


@pytest.mark.parametrize("fault", ["invalidation", "outbox", "commit", "settlement"])
def test_cancellation_transaction_failures_are_truthful(
    db_session, unclaimed, transactions, monkeypatch, caplog, fault,
):
    _, project_id, reservation, job, _ = unclaimed

    def fail(*_args, **_kwargs):
        raise RuntimeError("private injected failure")

    if fault == "invalidation":
        monkeypatch.setattr(lifecycle, "end_execution", fail)
    elif fault == "outbox":
        monkeypatch.setattr(lifecycle, "close_outbox", fail)
    elif fault == "commit":
        @contextmanager
        def failed_commit():
            with transactions() as session:
                yield session
                session.flush()
                fail()
        monkeypatch.setattr(lifecycle, "database_session", failed_commit)
    else:
        monkeypatch.setattr(financial, "reconcile_failed_reservation", fail)
        result = lifecycle.cancel_analysis(project_id, job.id)
        assert result.cancellation_applied and result.credit_disposition == "held"
        assert result.reconciliation_required and result.financial_state_verified
        assert job.status == Status.FAILED and job.execution_generation == 1
        assert db_session.get(DispatchOutbox, job.id).state == "closed"
        assert any(getattr(record, "diagnostic_event", None) == "analysis.cancellation_reconciliation_failed"
                   for record in caplog.records)
        return
    with pytest.raises(HTTPException) as error:
        lifecycle.cancel_analysis(project_id, job.id)
    assert error.value.failure.code == "LIFECYCLE_PERSISTENCE_FAILED"
    assert (job.status, job.execution_generation, reservation.state) == (Status.PENDING, 0, "reserved")
    assert db_session.get(DispatchOutbox, job.id).state == "pending"
    assert not any(getattr(record, "diagnostic_event", None) == "analysis.cancellation_committed"
                   for record in caplog.records)


def test_incident_archive_restore_and_operator_resolution(db_session, incident, operator_env, transactions, monkeypatch):
    reservation, job, operation = incident
    owner, project_id, reservation_id = reservation.user_id, reservation.project_id, reservation.id
    before = dict(operation.provider_details), _budgets(db_session), db_session.scalars(select(UsageEvent.id)).all()
    assert not lifecycle.cancel_analysis(project_id, job.id).cancellation_applied
    archived = lifecycle.set_analysis_visibility(project_id, reservation_id, archived=True)
    assert archived.visibility_changed and archived.reconciliation_required
    assert not lifecycle.set_analysis_visibility(project_id, reservation_id, archived=True).visibility_changed
    assert _workspace(db_session) == []
    assert _workspace(db_session, "archived")[0]["analysis"].reservation_id == reservation_id
    counts = account_usage.execution_counts(account_usage.reservation_executions(db_session, owner, held_only=True))
    assert counts == {"active_executions": 0, "unverified_executions": 0}
    assert account_usage.balance(db_session, owner) == dict(granted=5, completed=0, reserved=1, available=4)
    assert job.error_code == "NEEDS_RECONCILIATION"
    assert db_session.get(DispatchOutbox, f"index:{job.id}") is None
    assert operation.provider_details["response_status"] == 200
    assert operation.provider_details["actual_billed_cost_usd"] is None
    assert before == (operation.provider_details, _budgets(db_session), db_session.scalars(select(UsageEvent.id)).all())
    restricted_project = project(db_session, current_principal.get())
    restricted_row = db_session.get(Project, restricted_project)
    restricted_row.content_1_url, restricted_row.content_2_url = URL, OTHER
    monkeypatch.setattr(admitted_ingestion, "database_session", transactions)
    monkeypatch.setattr(admitted_ingestion, "paid_configuration", lambda *_: None)
    monkeypatch.setattr(admitted_ingestion, "enforce_rate", lambda *_: None)
    monkeypatch.setattr(admitted_ingestion, "maintain_owner", lambda **_: None)
    publications = []
    monkeypatch.setattr("app.workers.dispatch_outbox.dispatch", lambda *, only_id: publications.append(only_id))
    # Archive and credit review do not obstruct a new submission after modern verified closure.
    accepted = admitted_ingestion.start(restricted_project, "restricted-project")
    assert publications == [accepted.job_id]
    assert account_usage.balance(db_session, owner) == dict(granted=5, completed=0, reserved=2, available=3)

    admitted = accepted
    assert admitted.status == Status.PENDING and publications == [admitted.job_id]
    assert db_session.get(DispatchOutbox, admitted.job_id).state == "pending"
    with private():
        decision = preview(operator_env, reservation)
        assert decision["permitted"]
        assert apply(operator_env, reservation, decision["preview"])["credit_delta"] == 1
    restored = lifecycle.set_analysis_visibility(project_id, reservation_id, archived=False)
    assert restored.visibility_changed and restored.credit_disposition == "released"
    assert not lifecycle.set_analysis_visibility(project_id, reservation_id, archived=False).visibility_changed
    assert _workspace(db_session, "archived") == []
    assert operation.provider_details == before[0] and _budgets(db_session) == before[1]


def test_visibility_rejects_active_unlinked_and_foreign_attempts(db_session, unclaimed, transactions):
    _, project_id, reservation, job, _ = unclaimed
    with pytest.raises(HTTPException) as active:
        lifecycle.set_analysis_visibility(project_id, reservation.id, archived=True)
    assert active.value.failure.code == "ANALYSIS_ARCHIVE_INELIGIBLE"
    reservation.job_id = None
    db_session.flush()
    assert _workspace(db_session)[0]["analysis"].execution_state == "unverified"
    with pytest.raises(HTTPException) as unlinked:
        lifecycle.cancel_analysis(project_id, job.id)
    assert unlinked.value.status_code == 409
    other = account(db_session)
    token = current_principal.set(other)
    try:
        for action in (
            lambda: lifecycle.cancel_analysis(project_id, job.id),
            lambda: lifecycle.set_analysis_visibility(project_id, reservation.id, archived=True),
            lambda: lifecycle.set_analysis_visibility(project_id, reservation.id, archived=False),
        ):
            with pytest.raises(HTTPException) as foreign:
                action()
            assert foreign.value.status_code == 404 and foreign.value.detail == "Analysis not found."
        assert _workspace(db_session) == []
    finally:
        current_principal.reset(token)


def test_ambiguous_or_mismatched_identities_never_close_unrelated_dispatch(
    db_session, unclaimed, transactions,
):
    principal, project_id, reservation, job, _ = unclaimed
    other = project(db_session, principal)
    with pytest.raises(HTTPException) as wrong_project:
        lifecycle.cancel_analysis(other, job.id)
    assert wrong_project.value.status_code == 404
    unrelated = AnalysisReservation(id=str(uuid4()), user_id=principal.user_id, project_id=other,
                                    idempotency_key="unrelated", fingerprint="fixture", state="failed")
    db_session.add(unrelated)
    db_session.flush()
    outbox = db_session.get(DispatchOutbox, job.id)
    outbox.reservation_id = unrelated.id
    with pytest.raises(HTTPException) as wrong_delivery:
        lifecycle.cancel_analysis(project_id, job.id)
    assert wrong_delivery.value.failure.code == "CANCELLATION_STATE_CONFLICT"
    assert (outbox.state, outbox.reservation_id, job.execution_generation) == ("pending", unrelated.id, 0)
    unrelated.project_id = project_id
    unrelated.job_id = job.id
    outbox.reservation_id = reservation.id
    _finish_failed(db_session, job)
    db_session.flush()
    with pytest.raises(HTTPException) as ambiguous:
        lifecycle.set_analysis_visibility(project_id, reservation.id, archived=True)
    assert ambiguous.value.failure.code == "ANALYSIS_ARCHIVE_INELIGIBLE"
    entry = next(row for row in _workspace(db_session) if row["project_id"] == project_id)["analysis"]
    assert entry.execution_state == "unverified" and entry.job_id is None
    assert reservation.archived_at is None and unrelated.archived_at is None


@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("fault", ["write", "commit"])
def test_visibility_failure_rolls_back_without_financial_changes(
    db_session, unclaimed, transactions, monkeypatch, archived, fault,
):
    principal, project_id, reservation, job, _ = unclaimed
    _finish_failed(db_session, job)
    if not archived:
        lifecycle.set_analysis_visibility(project_id, reservation.id, archived=True)
    before = account_usage.balance(db_session, principal.user_id)

    def reject_write(*_):
        raise RuntimeError("private visibility failure")

    @contextmanager
    def faulting_transaction():
        with transactions() as session:
            if fault == "write":
                event.listen(session, "before_flush", reject_write)
            try:
                yield session
                session.flush()
                if fault == "commit":
                    reject_write()
            finally:
                if fault == "write":
                    event.remove(session, "before_flush", reject_write)

    monkeypatch.setattr(lifecycle, "database_session", faulting_transaction)
    with pytest.raises(HTTPException) as rejected:
        lifecycle.set_analysis_visibility(project_id, reservation.id, archived=archived)
    assert rejected.value.failure.code == "LIFECYCLE_PERSISTENCE_FAILED"
    assert (reservation.archived_at is not None) is (not archived)
    assert account_usage.balance(db_session, principal.user_id) == before


def test_archived_hold_stays_eligible_for_automatic_reconciliation(db_session, unclaimed, transactions):
    _, project_id, reservation, job, _ = unclaimed
    _finish_failed(db_session, job)
    db_session.get(DispatchOutbox, job.id).state = "closed"
    archived = lifecycle.set_analysis_visibility(project_id, reservation.id, archived=True)
    assert archived.reconciliation_required
    assert financial.reconcile_failed_reservation(reservation.id, owner_user_id=reservation.user_id).credits_released == 1
    snapshot = _workspace(db_session, "archived")[0]["analysis"]
    assert snapshot.credit_disposition == "released" and not snapshot.reconciliation_required


def test_workspace_filters_before_pagination_and_keeps_newer_attempt(db_session, unclaimed, transactions):
    principal, project_id, old, job, _ = unclaimed
    _finish_failed(db_session, job, code="QUEUE_EXPIRED")
    db_session.get(DispatchOutbox, job.id).state = "closed"
    assert financial.reconcile_failed_reservation(old.id, owner_user_id=principal.user_id).credits_released == 1
    newer, _ = account_usage.reserve(db_session, principal, project_id, "newer-attempt")
    latest_job = JobRepository(db_session).create(project_id)
    newer.job_id = latest_job.id
    for n in range(55):
        history = AnalysisReservation(
            id=str(uuid4()), user_id=principal.user_id, project_id=project_id, state="failed",
            idempotency_key=f"historical-{n}", fingerprint="fixture",
            created_at=old.created_at - timedelta(days=1),
        )
        db_session.add(history)
    db_session.flush()
    assert lifecycle.set_analysis_visibility(project_id, old.id, archived=True).terminal_reason == "expired"
    assert _workspace(db_session)[0]["analysis"].reservation_id == newer.id
    assert _workspace(db_session, "archived", limit=1)[0]["analysis"].job_id == job.id
    assert _workspace(db_session, "archived", limit=1)[0]["is_latest_attempt"] is False
    assert _workspace(db_session, "archived", limit=1, offset=1) == []
    assert len(_workspace(db_session, "history", limit=100)) == 56
    lifecycle.set_analysis_visibility(project_id, old.id, archived=False)
    assert len(_workspace(db_session, "history", limit=100)) == 57
    assert _workspace(db_session)[0]["analysis"].reservation_id == newer.id

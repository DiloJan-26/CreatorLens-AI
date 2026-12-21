"""Execution races run by the existing disposable PostgreSQL account gate."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from celery.exceptions import Reject
from app.core.failures import Failure, OperationFailure
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.access import current_principal
from app.db.models.account import (
    ACTIVE_STATES, AnalysisReservation, BudgetAccount, DispatchOutbox, ProviderOperation, UsageEvent, UserEntitlement,
)
from app.db.models.ingestion_job import IngestionJob
from app.db.models.project import Project
from app.db.repositories import storage_repository as storage
from app.db.repositories.job_repository import JobRepository
from app.db.repositories.extraction_receipt_repository import verify_receipts, verified_publication_digest
from app.extraction import accounting
from app.db.models.extraction_receipt import ExtractionReceipt
from app.schemas.ingestion import IngestionJobStatus as Status
from app.services.account_usage import reserve
from app.services import execution_authority as authority
from app.services import execution_recovery as recovery
from app.services import analysis_lifecycle, provider_admission, usage_reconciliation
from app.services.provider_settlement import EXTRACTION_KINDS, OUTCOME_EVENT, UNRESOLVED_STATES
from app.workers import dispatch_outbox as relay
from app.workers import job_runtime, owned_execution
from tests.extraction_receipt_fixtures import owned_chunk, persist_slot
from tests.unit.test_account_entitlements import account, project
from tests.unit.test_bounded_extraction import URL, OTHER, settings


def extraction_capacity_rows(session):
    """Inspect the same schema-wide kinds and states as accounting.admit."""
    return session.execute(select(
        ProviderOperation.id, ProviderOperation.kind, ProviderOperation.state,
        ProviderOperation.project_id, ProviderOperation.reservation_id,
        AnalysisReservation.job_id, IngestionJob.status.label("job_status"),
    ).join(AnalysisReservation, AnalysisReservation.id == ProviderOperation.reservation_id)
        .outerjoin(IngestionJob, IngestionJob.id == AnalysisReservation.job_id)
        .where(ProviderOperation.kind.in_(EXTRACTION_KINDS), ProviderOperation.state.in_(UNRESOLVED_STATES))
        .order_by(ProviderOperation.id)).all()


def prepare_extraction_job(session, config):
    principal = account(session)
    project_id = project(session, principal)
    row = session.get(Project, project_id)
    row.content_1_url, row.content_2_url = URL, OTHER
    reservation, _ = reserve(session, principal, project_id, "race-analysis")
    job = JobRepository(session).create(project_id)
    reservation.job_id = job.id
    authority.initialize_deadlines(session, job, config)
    session.add(DispatchOutbox(id=job.id, reservation_id=reservation.id,
                               task_name="creatorlens.ingest_project", argument=job.id))
    return principal, authority.ExecutionClaim(job.id, project_id, reservation.id, principal.user_id, "extraction", 0)


def run(principal, claim, action):
    token = current_principal.set(principal)
    try:
        with authority.execution_scope(claim):
            return action()
    finally:
        current_principal.reset(token)


def _compete(race, left, right, *, left_first):
    if left_first is None:
        return race(left, right, normalize_rejections=False)
    if left_first:
        return left(), right()
    right_result = right()
    return left(), right_result


def admit_extraction(database, config, principal, claim):
    with database() as session:
        return run(principal, claim, lambda: accounting.admit(
            session, principal, claim.project_id, "content_1", URL, "youtube", "metadata", settings=config, rate=False,
        ))


def _claim_dispatch(database, principal, claim, operation_id):
    with database() as session:
        details = run(principal, claim, lambda: accounting.claim(session, operation_id, principal))
        assert details["execution_generation"] == claim.generation


def _check_recorded_outcome(session, claim, row, *, state, response_status, provenance):
    evidence = session.scalar(select(UsageEvent).where(UsageEvent.event_key == f"{OUTCOME_EVENT}:{row.id}"))
    assert evidence.user_id == claim.user_id
    assert evidence.details == {
        "job_id": claim.job_id, "project_id": claim.project_id, "reservation_id": claim.reservation_id,
        "operation_id": row.id, "attempt": row.attempt, "outcome": state, "provenance": provenance,
        "dispatch": "sent" if response_status else "not_sent", "response_received": response_status is not None,
        "response_status": response_status, "verified_duration_seconds": 30 if response_status else None,
        "actual_billed_cost_usd": None if response_status else 0,
        "known_billable_quantity": None if response_status else 0,
    }


def verify_provider_admission_invalidation(database, config, principal, live, race, *, admission_first=None):
    with database() as session:
        before = extraction_capacity_rows(session)
        global_ceiling = session.get(BudgetAccount, "global").reserved_usd

    def admit_or_stale():
        try:
            return admit_extraction(database, config, principal, live)
        except authority.ExecutionRejected as exc:
            assert exc.failure.code == "STALE_EXECUTION"
            return None

    def invalidate():
        with database() as session:
            return authority.invalidate_execution(session, live)

    operation_id, invalidated = _compete(race, admit_or_stale, invalidate, left_first=admission_first)
    assert invalidated is True
    if admission_first is not None:
        assert (operation_id is not None) is admission_first
    with database() as session:
        job = session.get(IngestionJob, live.job_id)
        assert (job.status, job.error_code, job.execution_generation, job.lease_expires_at) == (
            "FAILED", "STALE_EXECUTION", live.generation + 1, None,
        )
        assert job.completed_at is not None
        assert session.get(AnalysisReservation, live.reservation_id).state == "processing"
        assert session.get(UserEntitlement, principal.user_id).reserved == 1
        assert session.get(Project, live.project_id).status == "created"
        operations = session.scalars(select(ProviderOperation).where(
            ProviderOperation.reservation_id == live.reservation_id,
        )).all()
        assert [(row.id, row.state) for row in operations] == ([(operation_id, "admitted")] if operation_id else [])
        assert session.get(BudgetAccount, principal.user_id).reserved_usd == (Decimal(".01") if operation_id else 0)
        current = extraction_capacity_rows(session)
        assert len(current) == len(before) + len(operations)
        if operation_id:
            assert operation_id in {row.id for row in current}
            assert not accounting.dispatch_recorded(session, operations[0])
        else:
            assert current == before
            assert session.scalar(select(UsageEvent.id).where(
                UsageEvent.user_id == principal.user_id, UsageEvent.kind == OUTCOME_EVENT,
            )) is None

    if operation_id:
        decision = usage_reconciliation.reconcile_no_send_operation(operation_id, owner_user_id=live.user_id)
        assert (decision.operation_id, decision.decision, decision.changed, decision.capacity_released) == (
            operation_id, "verified_no_send", True, True,
        )
        with pytest.raises(authority.ExecutionRejected) as rejected:
            _claim_dispatch(database, principal, live, operation_id)
        assert rejected.value.failure.code == "STALE_EXECUTION"
        with database() as session:
            row = session.get(ProviderOperation, operation_id)
            assert (row.kind, row.state, row.reserved_quantity) == ("extraction_metadata", "safe_failure", 1)
            assert not accounting.dispatch_recorded(session, row)
            _check_recorded_outcome(session, live, row, state="safe_failure", response_status=None,
                                    provenance="fenced_supadata_no_send")
            assert extraction_capacity_rows(session) == before
            assert session.get(UserEntitlement, principal.user_id).reserved == 1
            assert session.get(BudgetAccount, principal.user_id).reserved_usd == Decimal(".01")
            assert session.get(BudgetAccount, "global").reserved_usd == global_ceiling + Decimal(".01")


def cancel(principal, claim):
    return run(principal, None, lambda: analysis_lifecycle.cancel_analysis(claim.project_id, claim.job_id))


def verify_cancelled(session, claim, *, generation, held=0, outbox_state="claimed"):
    job = session.get(IngestionJob, claim.job_id)
    entitlement = session.get(UserEntitlement, claim.user_id)
    reservation = session.get(AnalysisReservation, claim.reservation_id)
    outbox = session.get(DispatchOutbox, claim.outbox_id)
    assert (job.status, job.error_code, job.execution_generation, job.lease_expires_at) == (
        "FAILED", "ANALYSIS_CANCELLED", generation, None,
    )
    assert (reservation.job_id, reservation.project_id, reservation.user_id) == (
        job.id, claim.project_id, claim.user_id,
    )
    assert (entitlement.reserved, entitlement.consumed) == (held, 0)
    assert (reservation.state in ACTIVE_STATES) is bool(held)
    assert outbox.state == outbox_state and outbox.reservation_id == reservation.id
    return reservation


def verify_cancellation_dispatch(database, config, principal, extraction, race, *, dispatch_first=None):
    with database() as session:
        before = extraction_capacity_rows(session)
        global_ceiling = session.get(BudgetAccount, "global").reserved_usd
    operation_id = admit_extraction(database, config, principal, extraction)
    with database() as session:
        admitted = extraction_capacity_rows(session)
        assert len(admitted) == len(before) + 1 and operation_id in {row.id for row in admitted}

    def dispatch_claim():
        try:
            _claim_dispatch(database, principal, extraction, operation_id)
        except authority.ExecutionRejected as exc:
            assert exc.failure.code == "STALE_EXECUTION"
            return False
        return True

    dispatched, cancelled = _compete(race, dispatch_claim, lambda: cancel(principal, extraction),
                                     left_first=dispatch_first)
    if dispatch_first is not None:
        assert dispatched is dispatch_first
    assert cancelled.cancellation_applied and cancelled.reconciliation_required is dispatched
    assert cancelled.credit_disposition == ("held" if dispatched else "released")
    generation = extraction.generation + 1
    with database() as session:
        verify_cancelled(session, extraction, generation=generation, held=int(dispatched))
        row = session.get(ProviderOperation, operation_id)
        assert (row.reservation_id, row.project_id, row.user_id, row.kind, row.slot, row.attempt) == (
            extraction.reservation_id, extraction.project_id, extraction.user_id, "extraction_metadata", "content_1", 1,
        )
        assert row.state == ("running" if dispatched else "safe_failure") and row.reserved_quantity == 1
        assert accounting.dispatch_recorded(session, row) is dispatched
        current = extraction_capacity_rows(session)
        unrelated = [entry for entry in current if entry.id != operation_id]
        assert unrelated == before and len(current) == len(before) + int(dispatched)
        assert session.get(BudgetAccount, principal.user_id).reserved_usd == Decimal(".01")
        assert session.get(BudgetAccount, "global").reserved_usd == global_ceiling + Decimal(".01")
        if dispatched:
            assert not accounting.has_operation_event(session, row, OUTCOME_EVENT)
        completed_at = session.get(IngestionJob, extraction.job_id).completed_at
        operation_key = row.operation_key
        assert operation_key

    assert dispatch_claim() is False
    if dispatched:
        with database() as session:
            late = run(principal, extraction, lambda: accounting.settle_outcome(
                session, operation_id, "completed", response_status=200, verified_duration=30, require_live_result=True,
            ))
        assert (late.operation_id, late.decision, late.capacity_released, late.response_accepted) == (
            operation_id, "recorded", True, False,
        )
        assert dispatch_claim() is False
        for stale_write in (
            lambda: admit_extraction(database, config, principal, extraction),
            lambda: run(principal, extraction, lambda: persist_slot(extraction.project_id, captions=True)),
            lambda: run(principal, replace(extraction, phase="index"),
                        lambda: storage.publish_rag_index(extraction.project_id, [], [])),
        ):
            with pytest.raises(authority.ExecutionRejected) as rejected:
                stale_write()
            assert rejected.value.failure.code == "STALE_EXECUTION"

    with database() as session:
        assert extraction_capacity_rows(session) == before
        verify_cancelled(session, extraction, generation=generation, held=int(dispatched))
        assert session.get(IngestionJob, extraction.job_id).completed_at == completed_at
        assert session.get(ExtractionReceipt, (extraction.job_id, "content_1")) is None
        assert session.get(BudgetAccount, principal.user_id).reserved_usd == Decimal(".01")
        assert session.get(BudgetAccount, "global").reserved_usd == global_ceiling + Decimal(".01")
        row = session.get(ProviderOperation, operation_id)
        assert (row.state, row.operation_key, row.reserved_quantity, row.attempt) == (
            "completed" if dispatched else "safe_failure", operation_key, 1, 1,
        )
        assert accounting.dispatch_recorded(session, row) is dispatched
        assert row.provider_details["actual_billed_cost_usd"] is None
        _check_recorded_outcome(session, extraction, row, state=row.state, response_status=200 if dispatched else None,
                                provenance="supadata_adapter" if dispatched else "fenced_supadata_no_send")
        assert accounting.has_operation_event(session, row, "extraction_completed" if dispatched else "extraction_safe_failure")
        assert len(session.scalars(select(ProviderOperation).where(
            ProviderOperation.reservation_id == extraction.reservation_id,
        )).all()) == 1
        releases = session.scalars(select(UsageEvent).where(
            UsageEvent.reference_id == extraction.reservation_id, UsageEvent.kind == "analysis_failed",
        )).all()
        assert len(releases) == int(not dispatched)
    assert storage.get_rag_chunks(extraction.project_id) == []


def assert_claim_invalidation_outcome(session, identity, deadline, started, invalidated, callbacks):
    job = session.get(IngestionJob, identity.job_id)
    outbox = session.get(DispatchOutbox, identity.outbox_id)
    reservation = session.get(AnalysisReservation, identity.reservation_id)
    entitlement = session.get(UserEntitlement, identity.user_id)
    assert type(invalidated) is bool
    assert job.execution_generation == 1 and job.execution_deadline_at == deadline
    assert (outbox.argument, outbox.reservation_id, outbox.task_name) == (
        identity.job_id, identity.reservation_id, "creatorlens.ingest_project",
    )
    assert (reservation.job_id, reservation.project_id, reservation.user_id) == (
        identity.job_id, identity.project_id, identity.user_id,
    )
    assert (entitlement.consumed, entitlement.reserved) == (0, 1)
    assert session.get(BudgetAccount, identity.user_id).reserved_usd == 0
    assert session.scalar(select(ProviderOperation.id).where(
        ProviderOperation.reservation_id == identity.reservation_id,
    )) is None
    claim_events = session.scalars(select(UsageEvent).where(
        UsageEvent.kind == "ingestion_claimed", UsageEvent.reference_id == identity.outbox_id,
    )).all()

    if invalidated is True:
        assert started == {"status": "FAILED"}
        assert callbacks == [] and claim_events == []
        assert (job.status, outbox.state, reservation.state) == ("FAILED", "pending", "reserved")
        assert job.lease_expires_at is None
        assert job.error_code == "STALE_EXECUTION" and job.completed_at is not None
    else:
        expected = replace(identity, generation=1)
        assert started == expected and callbacks == [expected]
        assert len(claim_events) == 1 and claim_events[0].user_id == identity.user_id
        assert (job.status, outbox.state, reservation.state) == ("EXTRACTING_METADATA", "claimed", "processing")
        assert job.lease_expires_at is not None and job.lease_expires_at <= deadline
        assert job.completed_at is None and job.error_code is None
    return job


def verify_execution_races(engine, monkeypatch):
    config = settings()

    @contextmanager
    def database():
        with Session(engine) as session, session.begin():
            yield session

    def prepare():
        with database() as session:
            return prepare_extraction_job(session, config)

    def race(left, right, *, normalize_rejections=True):
        barrier = Barrier(2)

        def compete(action):
            barrier.wait(timeout=10)
            try:
                return action()
            except (Reject, authority.ExecutionRejected):
                if not normalize_rejections:
                    raise
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(compete, (left, right)))

    def worker(phase, identity):
        return owned_execution.owned_task(phase)(lambda _: authority.current_execution.get())(identity.job_id)

    def prepare_receipts(principal, claim):
        def write():
            persist_slot(claim.project_id, "content_1")
            persist_slot(claim.project_id, "content_2")
        run(principal, claim, write)

    def queue(principal, claim):
        run(principal, claim, lambda: owned_execution.queue_index(claim.reservation_id, claim.job_id))
        return True

    def handoff(principal, claim):
        prepare_receipts(principal, claim)
        queue(principal, claim)

    def revoke(claim):
        with database() as session:
            return authority.invalidate_execution(session, claim)

    with monkeypatch.context() as patch:
        for module in (owned_execution, storage, job_runtime, recovery, relay, provider_admission,
                       usage_reconciliation, analysis_lifecycle):
            patch.setattr(module, "database_session", database)
        patch.setattr(owned_execution, "get_settings", lambda: config)
        patch.setattr("app.workers.dispatch_outbox.dispatch", lambda **_: 1)
        patch.setattr("app.services.provider_admission.paid_configuration", lambda *_: Decimal(".01"))
        patch.setattr(accounting, "configuration", lambda _: None)

        for competing_worker in (True, False):
            principal, identity = prepare()
            live = worker("extraction", identity)

            def record_denial():
                try:
                    return run(principal, live, lambda: job_runtime.retry_or_fail_job(
                        None, job_id=live.job_id, project_id=live.project_id,
                        exc=accounting.extraction_denial(
                            409, "Historical source requires review.", "HISTORICAL_EXTRACTION_REVIEW",
                        ), error_code="INGESTION_FAILED", fallback_message="Background ingestion failed.",
                    ))
                except job_runtime.WorkerTaskFailedError as exc:
                    assert exc.recording_error is None
                    assert str(exc) == "Historical source requires review. Analysis credit released."
                    return "recorded"

            def reconcile_credit():
                return usage_reconciliation.reconcile_failed_reservation(live.reservation_id, owner_user_id=live.user_id)

            first, second = race(record_denial, record_denial if competing_worker else reconcile_credit,
                                 normalize_rejections=False)
            if competing_worker:
                assert (first, second) in [("recorded", Status.FAILED), (Status.FAILED, "recorded")]
            else:
                assert first == "recorded"
                assert second.reason in {"already_closed", "execution_unverified"} and second.credits_released == 0
            with database() as session:
                job = session.get(IngestionJob, live.job_id)
                assert (job.status, job.error_code, job.execution_generation, job.lease_expires_at) == (
                    "FAILED", "HISTORICAL_EXTRACTION_REVIEW", live.generation + 1, None,
                )
                assert job.completed_at is not None
                assert session.get(Project, live.project_id).status == "failed"
                assert session.get(DispatchOutbox, live.outbox_id).state == "claimed"
                assert session.get(AnalysisReservation, live.reservation_id).state == "failed"
                entitlement = session.get(UserEntitlement, live.user_id)
                assert (entitlement.reserved, entitlement.consumed) == (0, 0)
                assert session.scalars(select(ProviderOperation.id).where(
                    ProviderOperation.reservation_id == live.reservation_id,
                )).all() == []
                assert session.scalars(select(UsageEvent.kind).where(
                    UsageEvent.reference_id == live.reservation_id, UsageEvent.kind.like("analysis_%"),
                ).order_by(UsageEvent.kind)).all() == ["analysis_failed", "analysis_reserved"]

        principal, identity = prepare()
        for phase, stage in (("extraction", "EXTRACTING_METADATA"), ("index", "EMBEDDING")):
            outcomes = race(lambda: worker(phase, identity), lambda: worker(phase, identity))
            claims = [value for value in outcomes if isinstance(value, authority.ExecutionClaim)]
            assert len(claims) == 1 and {"status": "deduplicated"} in outcomes
            claim = claims[0]
            with database() as session:
                assert session.get(IngestionJob, claim.job_id).status == stage
                assert session.get(IngestionJob, claim.job_id).execution_generation == claim.generation
                assert session.get(DispatchOutbox, claim.outbox_id).state == "claimed"
                assert session.get(AnalysisReservation, claim.reservation_id).state == "processing"
            if phase == "extraction":
                handoff(principal, claim)

        for first in ("concurrent", "invalidation", "claim"):
            _, identity = prepare()
            with database() as session:
                deadline = session.get(IngestionJob, identity.job_id).execution_deadline_at
            callbacks = []

            @owned_execution.owned_task("extraction")
            def claim_and_record(_):
                claim = authority.current_execution.get()
                callbacks.append(claim)
                return claim

            if first == "concurrent":
                started, invalidated = race(
                    lambda: claim_and_record(identity.job_id), lambda: revoke(identity),
                    normalize_rejections=False,
                )
            elif first == "invalidation":
                invalidated = revoke(identity)
                started = claim_and_record(identity.job_id)
                assert invalidated is True
            else:
                started = claim_and_record(identity.job_id)
                invalidated = revoke(identity)
                assert invalidated is False
            if invalidated is False:
                assert claim_and_record(identity.job_id) == {"status": "deduplicated"}
            assert revoke(identity) is False
            with database() as session:
                job = assert_claim_invalidation_outcome(session, identity, deadline, started, invalidated, callbacks)
                if invalidated is False:
                    assert authority.database_now(session) < job.lease_expires_at

        for admission_first in (None, True, False):
            principal, identity = prepare()
            live = worker("extraction", identity)
            verify_provider_admission_invalidation(database, config, principal, live, race,
                                                   admission_first=admission_first)

        principal, identity = prepare()
        live = worker("extraction", identity)
        result, invalidated = race(
            lambda: run(principal, live, lambda: persist_slot(live.project_id, captions=True)),
            lambda: revoke(live),
        )
        assert invalidated
        with database() as session:
            assert session.get(IngestionJob, live.job_id).status == "FAILED"
            assert session.get(AnalysisReservation, live.reservation_id).state == "processing"
            assert session.get(UserEntitlement, principal.user_id).reserved == 1
            assert session.get(Project, live.project_id).status == "created"
            assert bool(storage.get_video_by_project_slot(live.project_id, "content_1")) == bool(result)
            receipt = session.get(ExtractionReceipt, (live.job_id, "content_1"))
            assert bool(receipt) == bool(result)
            if receipt:
                assert receipt.reservation_id == live.reservation_id
                assert receipt.execution_generation == live.generation
            assert session.scalar(select(ProviderOperation.id).where(
                ProviderOperation.reservation_id == live.reservation_id,
            )) is None

        for contender in ("invalidation", "handoff", "incomplete_handoff"):
            principal, identity = prepare()
            live = worker("extraction", identity)
            identifier = f"index:{live.job_id}"
            if contender == "incomplete_handoff":
                run(principal, live, lambda: persist_slot(live.project_id))
                callbacks = []
                index = owned_execution.owned_task("index")(lambda _: callbacks.append(live.job_id))

                def incomplete_handoff():
                    try:
                        queue(principal, live)
                    except OperationFailure as exc:
                        assert exc.failure.code == "EXTRACTION_RECEIPT_MISSING"
                        return False
                    raise AssertionError("Incomplete source evidence produced an indexing handoff.")

                assert race(incomplete_handoff, lambda: index(live.job_id)) == [False, False]
                assert callbacks == []
                with database() as session:
                    job = session.get(IngestionJob, live.job_id)
                    assert job.status == "EXTRACTING_METADATA" and job.lease_expires_at is not None
                    assert session.get(DispatchOutbox, identifier) is None and job.execution_generation == 1
                continue
            prepare_receipts(principal, live)
            compete = (lambda: revoke(live)) if contender == "invalidation" else (lambda: queue(principal, live))
            queued, other = race(lambda: queue(principal, live), compete)
            with database() as session:
                job = session.get(IngestionJob, live.job_id)
                outbox = session.get(DispatchOutbox, identifier)
                reservation = session.get(AnalysisReservation, live.reservation_id)
                entitlement = session.get(UserEntitlement, principal.user_id)
                assert reservation.state == "processing" and job.lease_expires_at is None
                assert (entitlement.reserved, entitlement.consumed) == (1, 0)
                assert session.scalar(select(ProviderOperation.id).where(
                    ProviderOperation.reservation_id == reservation.id,
                )) is None
                if contender == "invalidation":
                    assert other and bool(outbox) == queued
                    assert job.status == "FAILED" and job.execution_generation == 2
                else:
                    assert (queued, other) in {(True, False), (False, True)}
                    assert job.status == "CHUNKING" and job.execution_generation == 1
                if outbox:
                    assert (outbox.id, outbox.argument, outbox.reservation_id, outbox.state) == (
                        identifier, job.id, reservation.id, "pending",
                    )

        principal, identity = prepare()
        handoff(principal, worker("extraction", identity))
        live = worker("index", identity)

        def publish(as_claim):
            chunk = owned_chunk(as_claim)
            return run(principal, as_claim, lambda: storage.publish_rag_index(live.project_id, [chunk], []))

        assert race(lambda: publish(live), lambda: publish(replace(live, generation=live.generation - 1))) == [True, False]
        assert [row["publication_id"] for row in storage.get_rag_chunks(live.project_id)] == [live.publication_id]

        run(principal, live, lambda: job_runtime.transition_job(live.job_id, Status.INDEXING))

        def complete():
            run(principal, live, lambda: job_runtime.complete_indexed_job(live.job_id, live.project_id, Status.PARTIAL_READY))
            return True

        # A rejected completion can report the terminal conflict as HTTP 409.
        from fastapi import HTTPException

        def complete_or_conflict():
            try:
                return complete()
            except HTTPException as exc:
                assert exc.status_code == 409
                return False

        completed, invalidated = race(complete_or_conflict, lambda: revoke(live))
        assert completed != invalidated
        with database() as session:
            job = session.get(IngestionJob, live.job_id)
            reservation = session.get(AnalysisReservation, live.reservation_id)
            entitlement = session.get(UserEntitlement, live.user_id)
            project_row = session.get(Project, live.project_id)
            assert job.lease_expires_at is None
            if completed:
                assert (job.status, reservation.state, entitlement.consumed, entitlement.reserved, project_row.status) == (
                    "PARTIAL_READY", "completed", 1, 0, "partial_ready",
                )
            else:
                assert (job.status, reservation.state, entitlement.consumed, entitlement.reserved, project_row.status) == (
                    "FAILED", "processing", 0, 1, "created",
                )

        principal, pending = prepare()
        attempts = race(
            lambda: relay._reserve_attempt(pending.outbox_id, config),
            lambda: relay._reserve_attempt(pending.outbox_id, config),
        )
        winners = [attempt for attempt in attempts if attempt is not None]
        assert len(winners) == 1 and winners[0].number == 1
        abandoned = winners[0]
        with database() as session:
            row = session.get(DispatchOutbox, pending.outbox_id)
            row.next_attempt_at = authority.database_now(session) - timedelta(microseconds=1)
        attempts = race(
            lambda: relay._reserve_attempt(pending.outbox_id, config),
            lambda: relay._reserve_attempt(pending.outbox_id, config),
        )
        winners = [attempt for attempt in attempts if attempt is not None]
        assert len(winners) == 1 and winners[0].number == 2
        attempt = winners[0]
        relay._record_attempt(abandoned, "uncertain", config)
        assert race(lambda: relay._record_attempt(attempt, "sent", config), lambda: revoke(pending)) == [None, True]
        assert relay._reserve_attempt(pending.outbox_id, config) is None
        with database() as session:
            job = session.get(IngestionJob, pending.job_id)
            outbox = session.get(DispatchOutbox, pending.outbox_id)
            reservation = session.get(AnalysisReservation, pending.reservation_id)
            assert (job.status, job.execution_generation, outbox.state, outbox.attempts, reservation.state) == (
                "FAILED", 1, "closed", 2, "reserved",
            )
            assert session.scalar(select(ProviderOperation.id).where(
                ProviderOperation.reservation_id == reservation.id,
            )) is None

        principal, identity = prepare()
        handoff(principal, worker("extraction", identity))
        interrupted = worker("index", identity)
        original = owned_chunk(interrupted)
        assert run(principal, interrupted, lambda: storage.publish_rag_index(identity.project_id, [original], []))
        with database() as session:
            job = session.get(IngestionJob, identity.job_id)
            job.lease_expires_at = authority.database_now(session) - timedelta(microseconds=1)

        results = race(
            lambda: recovery.recover_job(identity.job_id, settings=config),
            lambda: recovery.recover_job(identity.job_id, settings=config),
        )
        assert sorted(result.action for result in results) == ["index_requeued", "unchanged"]
        recovered = worker("index", identity)
        assert (recovered.generation, recovered.extraction_generation) == (interrupted.generation + 1, 1)
        assert storage.get_rag_chunks(identity.project_id) == [original.model_dump()]
        candidate = owned_chunk(recovered)
        results = race(
            lambda: run(principal, interrupted, lambda: storage.publish_rag_index(
                identity.project_id, [original], [original.model_dump()],
            )),
            lambda: run(principal, recovered, lambda: storage.publish_rag_index(
                identity.project_id, [candidate], [original.model_dump()],
            )),
        )
        assert results == [False, True]
        assert storage.get_rag_chunks(identity.project_id) == [candidate.model_dump()]

        run(principal, recovered, lambda: job_runtime.transition_job(recovered.job_id, Status.INDEXING))
        with database() as session:
            job = session.get(IngestionJob, recovered.job_id)
            job.lease_expires_at = authority.database_now(session) - timedelta(microseconds=1)
        config.indexing_recovery_max_attempts = 1
        def late_completion():
            try:
                run(principal, recovered, lambda: job_runtime.complete_indexed_job(
                    recovered.job_id, recovered.project_id, Status.PARTIAL_READY,
                ))
            except HTTPException as exc:
                assert exc.status_code == 409
                return False
            return True

        closed, late = race(lambda: recovery.recover_job(identity.job_id, settings=config), late_completion)
        assert closed.reason == "INDEX_RECOVERY_EXHAUSTED" and late is False
        with database() as session:
            job = session.get(IngestionJob, identity.job_id)
            reservation = session.get(AnalysisReservation, identity.reservation_id)
            entitlement = session.get(UserEntitlement, principal.user_id)
            assert (job.status, job.retry_count, reservation.state, entitlement.reserved, entitlement.consumed) == (
                "FAILED", 1, "processing", 1, 0,
            )
            assert session.get(ExtractionReceipt, (job.id, "content_1")).execution_generation == 1
        assert storage.get_rag_chunks(identity.project_id) == [candidate.model_dump()]

        # A financially held terminal job frees capacity. The same entitlement
        # lock prevents a simultaneous admission from seeing a partial closure.
        principal, identity = prepare()
        claim = worker("extraction", identity)
        with database() as session:
            next_project = project(session, principal)
            alternate_project = project(session, principal)

        def new_admission(project_id, key):
            with database() as session:
                try:
                    return reserve(session, principal, project_id, key)[0].id
                except HTTPException as exc:
                    assert exc.status_code == 409
                    return None

        admitted, invalidated = race(lambda: new_admission(next_project, "capacity-race"), lambda: revoke(claim),
                                     normalize_rejections=False)
        assert invalidated is True
        if admitted is None:
            admitted = new_admission(next_project, "capacity-race")
        assert admitted and new_admission(alternate_project, "another-active-work") is None
        with database() as session:
            assert session.get(IngestionJob, claim.job_id).status == "FAILED"
            assert session.get(AnalysisReservation, claim.reservation_id).state == "processing"
            assert session.get(UserEntitlement, principal.user_id).reserved == 2

        for dispatch_first in (False, True):
            principal, identity = prepare()
            claim = worker("extraction", identity)
            operation_id = admit_extraction(database, config, principal, claim)
            if not dispatch_first:
                assert revoke(claim) is True

            def dispatch_approved():
                with database() as session:
                    try:
                        details = run(principal, claim, lambda: accounting.claim(session, operation_id, principal))
                    except authority.ExecutionRejected as exc:
                        assert exc.failure.code == "STALE_EXECUTION"
                        return False
                    assert details["execution_generation"] == claim.generation
                    return True

            def verify_no_send():
                return usage_reconciliation.reconcile_no_send_operation(operation_id, owner_user_id=claim.user_id)

            dispatched, decision = race(dispatch_approved, verify_no_send, normalize_rejections=False)
            assert dispatched is dispatch_first
            assert (decision.decision, decision.capacity_released) == (
                ("no_send_unverified", False) if dispatch_first else ("verified_no_send", True)
            )
            if dispatch_first:
                assert revoke(claim) is True
                assert verify_no_send().decision == "no_send_unverified"
            with database() as session:
                row = session.get(ProviderOperation, operation_id)
                assert row.state == ("running" if dispatch_first else "safe_failure")
                assert accounting.dispatch_recorded(session, row) is dispatch_first
                assert session.get(UserEntitlement, claim.user_id).reserved == 1
                assert session.get(BudgetAccount, claim.user_id).reserved_usd == Decimal(".01")

        # The dispatch-winning operation can settle whether the age marker
        # acquired its transaction lock before the provider callback or after.
        with database() as session:
            session.get(ProviderOperation, operation_id).created_at = authority.database_now(session) - timedelta(days=1)

        def late_response():
            with database() as session:
                return accounting.settle_outcome(session, operation_id, "completed", response_status=200,
                                                 verified_duration=30, require_live_result=True)

        def mark():
            with database() as session:
                return usage_reconciliation.mark_uncertain_operations(session)

        late, marked = race(late_response, mark, normalize_rejections=False)
        assert marked in {0, 1}
        assert (late.decision, late.capacity_released, late.response_accepted) == ("recorded", True, False)
        with database() as session:
            operation = session.get(ProviderOperation, operation_id)
            assert operation.state == "completed" and operation.provider_details["actual_billed_cost_usd"] is None
            assert session.get(IngestionJob, claim.job_id).status == "FAILED"
            assert session.get(UserEntitlement, claim.user_id).reserved == 1
            assert session.get(BudgetAccount, claim.user_id).reserved_usd == Decimal(".01")

        principal, identity = prepare()
        claim = worker("extraction", identity)

        def release():
            return usage_reconciliation.reconcile_failed_reservation(claim.reservation_id, owner_user_id=claim.user_id)

        result, revoked = race(release, lambda: revoke(claim), normalize_rejections=False)
        assert revoked is True and result.reason in {"execution_unverified", "credit_released"}
        other_releases = race(release, release, normalize_rejections=False)
        assert sum(item.credits_released for item in (result, *other_releases)) == 1
        with database() as session:
            entitlement = session.get(UserEntitlement, claim.user_id)
            assert (entitlement.reserved, entitlement.consumed) == (0, 0)
            assert session.get(AnalysisReservation, claim.reservation_id).state == "failed"
            assert session.get(BudgetAccount, claim.user_id).reserved_usd == 0
            assert len(session.scalars(select(UsageEvent).where(
                UsageEvent.event_key == f"analysis_failed:{claim.reservation_id}",
            )).all()) == 1

        # A genuinely completed project can subsequently admit Assistant work.
        # A stale extraction failure cannot undo its known outcome while completion commits.
        principal, identity = prepare()
        extraction = worker("extraction", identity)
        extraction_operation = admit_extraction(database, config, principal, extraction)
        with database() as session:
            run(principal, extraction, lambda: accounting.claim(session, extraction_operation, principal))
            assert accounting.finish(session, extraction_operation, "completed", response_status=200, verified_duration=30)
        handoff(principal, extraction)
        ready = worker("index", identity)
        assert run(principal, ready, lambda: storage.publish_rag_index(ready.project_id, [owned_chunk(ready)], []))
        run(principal, ready, lambda: job_runtime.transition_job(ready.job_id, Status.INDEXING))

        def record_stale_failure():
            with database() as session:
                return accounting.settle_outcome(session, extraction_operation, "needs_reconciliation")

        _, stale = race(
            lambda: run(principal, ready, lambda: job_runtime.complete_indexed_job(
                ready.job_id, ready.project_id, Status.PARTIAL_READY,
            )),
            record_stale_failure, normalize_rejections=False,
        )
        assert (stale.decision, stale.changed) == ("unchanged", False)
        # A late failure of independent Assistant work cannot reopen the completed credit.
        with database() as session:
            operation_id = provider_admission.admit(session, principal, ready.project_id, "assistant",
                                                    settings=provider_admission.get_settings(), rate=False)
        _, late = race(
            lambda: run(principal, None, lambda: job_runtime.complete_indexed_job(
                ready.job_id, ready.project_id, Status.PARTIAL_READY,
            )),
            lambda: provider_admission.finish(operation_id, known_response=False),
            normalize_rejections=False,
        )
        assert late.decision == "uncertain"
        with database() as session:
            entitlement = session.get(UserEntitlement, ready.user_id)
            assert (entitlement.reserved, entitlement.consumed) == (0, 1)
            assert session.get(AnalysisReservation, ready.reservation_id).state == "completed"
            assert session.get(IngestionJob, ready.job_id).status == "PARTIAL_READY"
            assert session.get(ProviderOperation, extraction_operation).state == "completed"
            assert session.get(ProviderOperation, operation_id).state == "needs_reconciliation"
            assert session.get(BudgetAccount, ready.user_id).reserved_usd == Decimal(".02")

        principal, pending = prepare()
        started, cancelled = race(lambda: worker("extraction", pending), lambda: cancel(principal, pending),
                                  normalize_rejections=False)
        assert cancelled.cancellation_applied
        claimed = isinstance(started, authority.ExecutionClaim)
        assert started == (replace(pending, generation=1) if claimed else {"status": "FAILED"})
        with database() as session:
            verify_cancelled(session, pending, generation=2 if claimed else 1,
                             outbox_state="claimed" if claimed else "closed")
            assert session.scalar(select(ProviderOperation.id).where(
                ProviderOperation.reservation_id == pending.reservation_id,
            )) is None

        for dispatch_first in (None, True, False):
            principal, pending = prepare()
            extraction = worker("extraction", pending)
            verify_cancellation_dispatch(database, config, principal, extraction, race, dispatch_first=dispatch_first)

        for competing_boundary in ("source", "handoff"):
            principal, pending = prepare()
            extraction = worker("extraction", pending)
            if competing_boundary == "handoff":
                prepare_receipts(principal, extraction)

            def persist_or_handoff():
                try:
                    if competing_boundary == "source":
                        run(principal, extraction, lambda: persist_slot(extraction.project_id, captions=True))
                    else:
                        queue(principal, extraction)
                except authority.ExecutionRejected as exc:
                    assert exc.failure.code == "STALE_EXECUTION"
                    return False
                return True

            wrote, cancelled = race(persist_or_handoff, lambda: cancel(principal, extraction),
                                    normalize_rejections=False)
            assert cancelled.cancellation_applied
            with database() as session:
                verify_cancelled(session, extraction, generation=2)
                if competing_boundary == "source":
                    assert bool(session.get(ExtractionReceipt, (extraction.job_id, "content_1"))) is wrote
                else:
                    outbox = session.get(DispatchOutbox, f"index:{extraction.job_id}")
                    assert (outbox.state if outbox else None) == ("closed" if wrote else None)

        # Keep real concurrent races and also prove each committed ordering.
        for competing_boundary, contender_first in (
            (boundary, first) for boundary in ("publication", "recovery", "completion")
            for first in (None, True, False)
        ):
            principal, pending = prepare()
            handoff(principal, worker("extraction", pending))
            live = worker("index", pending)
            chunk = owned_chunk(live)
            if competing_boundary == "completion":
                assert run(principal, live, lambda: storage.publish_rag_index(live.project_id, [chunk], []))
                run(principal, live, lambda: job_runtime.transition_job(live.job_id, Status.INDEXING))
            if competing_boundary == "recovery":
                with database() as session:
                    session.get(IngestionJob, live.job_id).lease_expires_at = (
                        authority.database_now(session) - timedelta(microseconds=1)
                    )

            def index_contender():
                if competing_boundary == "recovery":
                    return recovery.recover_job(live.job_id, settings=config).action
                try:
                    if competing_boundary == "publication":
                        return run(principal, live, lambda: storage.publish_rag_index(live.project_id, [chunk], []))
                    run(principal, live, lambda: job_runtime.complete_indexed_job(
                        live.job_id, live.project_id, Status.PARTIAL_READY,
                    ))
                except HTTPException as exc:
                    if competing_boundary == "publication":
                        assert isinstance(exc, authority.ExecutionRejected) and exc.failure.code == "STALE_EXECUTION"
                    else:
                        assert exc.status_code == 409 and exc.detail == "The job already has a different terminal result."
                    return False
                return True

            outcome, cancelled = _compete(
                race, index_contender, lambda: cancel(principal, live), left_first=contender_first,
            )
            publication_committed = (competing_boundary == "completion"
                                     or (competing_boundary == "publication" and outcome is True))
            published = storage.get_rag_chunks(live.project_id)
            assert published == ([chunk.model_dump()] if publication_committed else [])
            with database() as session:
                job = session.get(IngestionJob, live.job_id)
                reservation = session.get(AnalysisReservation, live.reservation_id)
                entitlement = session.get(UserEntitlement, live.user_id)
                if publication_committed:
                    # Cancellation revokes execution, not committed publication
                    # history. Validate the original publication's exact lineage.
                    accepted = verify_receipts(session, live, session.get(Project, live.project_id), "cancellation_fixture")
                    assert job.index_publication_digest == verified_publication_digest(
                        session, live, accepted, "cancellation_fixture",
                    )
                    assert chunk.publication_id == live.publication_id and live.generation == 2
                else:
                    assert job.index_publication_digest is None
                if competing_boundary == "completion" and outcome is True:
                    assert not cancelled.cancellation_applied and cancelled.terminal_reason == "partial_ready"
                    assert job.status == "PARTIAL_READY" and reservation.state == "completed"
                    assert (entitlement.reserved, entitlement.consumed) == (0, 1)
                    assert session.get(Project, live.project_id).status == "partial_ready"
                else:
                    assert cancelled.cancellation_applied
                    verify_cancelled(session, live, generation=3, held=int(publication_committed),
                                     outbox_state="closed" if outcome == "index_requeued" else "claimed")
                    assert reservation.state == ("processing" if publication_committed else "failed")
                    assert cancelled.credit_disposition == ("held" if publication_committed else "released")
                    assert cancelled.reconciliation_required is publication_committed
                    assert cancelled.financial_state_verified
                    assert session.get(Project, live.project_id).status == "created"
                assert session.scalar(select(ProviderOperation.id).where(
                    ProviderOperation.reservation_id == live.reservation_id,
                )) is None
                assert session.get(BudgetAccount, live.user_id).reserved_usd == 0
                terminal_events = session.scalars(select(UsageEvent.kind).where(
                    UsageEvent.reference_id == live.reservation_id,
                    UsageEvent.kind.in_(("analysis_failed", "analysis_completed")),
                )).all()
                assert terminal_events == (["analysis_completed"] if reservation.state == "completed"
                                           else ["analysis_failed"] if reservation.state == "failed" else [])
                if competing_boundary == "recovery":
                    assert outcome in {"index_requeued", "unchanged"}
            if cancelled.cancellation_applied:
                decision = usage_reconciliation.reconcile_failed_reservation(
                    live.reservation_id, owner_user_id=live.user_id,
                )
                assert (decision.reason, decision.changed, decision.credits_released) == (
                    "publication_or_completion_protected" if publication_committed else "already_closed", False, 0,
                )

        principal, pending = prepare()
        cancelled, duplicate = race(lambda: cancel(principal, pending), lambda: cancel(principal, pending),
                                    normalize_rejections=False)
        assert sorted([cancelled.cancellation_applied, duplicate.cancellation_applied]) == [False, True]
        with database() as session:
            verify_cancelled(session, pending, generation=1, outbox_state="closed")
            assert session.scalar(select(UsageEvent).where(
                UsageEvent.event_key == f"analysis_failed:{pending.reservation_id}",
            )) is not None

        principal, pending = prepare()
        settled, cancelled = race(
            lambda: usage_reconciliation.reconcile_failed_reservation(
                pending.reservation_id, owner_user_id=principal.user_id,
            ),
            lambda: cancel(principal, pending), normalize_rejections=False,
        )
        assert cancelled.cancellation_applied
        assert settled.reason in {"execution_unverified", "already_closed", "credit_released"}
        with database() as session:
            verify_cancelled(session, pending, generation=1, outbox_state="closed")

        def visibility(principal, claim, archived):
            return run(principal, None, lambda: analysis_lifecycle.set_analysis_visibility(
                claim.project_id, claim.reservation_id, archived=archived,
            ))

        def newer_reservation(principal, claim):
            with database() as session:
                row, created = reserve(session, principal, claim.project_id, "new-review")
                assert created
                job = JobRepository(session).create(claim.project_id)
                row.job_id = job.id
                return row.id, job.id

        principal, pending = prepare()
        assert cancel(principal, pending).credit_disposition == "released"
        archived, (new_id, new_job) = race(
            lambda: visibility(principal, pending, True), lambda: newer_reservation(principal, pending),
            normalize_rejections=False,
        )
        assert archived.visibility_changed
        with database() as session:
            active = run(principal, None, lambda: analysis_lifecycle.list_workspace(
                session, limit=20, offset=0, visibility="active",
            ))
            assert [row["analysis"].reservation_id for row in active] == [new_id]
            assert session.get(AnalysisReservation, new_id).job_id == new_job
            assert session.get(UserEntitlement, pending.user_id).reserved == 1

        principal, pending = prepare()
        with patch.context() as skip_post_cancel:
            def defer_settlement(*_args, **_kwargs):
                raise RuntimeError("Simulated post-cancellation settlement outage")
            skip_post_cancel.setattr(usage_reconciliation, "reconcile_failed_reservation", defer_settlement)
            assert cancel(principal, pending).credit_disposition == "held"
        archived, settled = race(
            lambda: visibility(principal, pending, True),
            lambda: usage_reconciliation.reconcile_failed_reservation(
                pending.reservation_id, owner_user_id=principal.user_id,
            ), normalize_rejections=False,
        )
        assert archived.visibility_changed and settled.credits_released == 1
        restore, archive = race(
            lambda: visibility(principal, pending, False), lambda: visibility(principal, pending, True),
            normalize_rejections=False,
        )
        assert restore.visibility_changed
        with database() as session:
            row = verify_cancelled(session, pending, generation=1, outbox_state="closed")
            assert (row.archived_at is not None) is archive.visibility_changed

        # Exact index failure settlement competes with existing authoritative paths.
        for competitor in ("completion", "failure", "reconciliation"):
            principal, pending = prepare()
            extracted = worker("extraction", pending)
            handoff(principal, extracted)
            live = worker("index", pending)
            if competitor == "completion":
                def publish_current():
                    chunks = [owned_chunk(live, slot) for slot in ("content_1", "content_2")]
                    assert storage.publish_rag_index(live.project_id, chunks, [])
                    job_runtime.transition_job(live.job_id, Status.INDEXING)
                run(principal, live, publish_current)

            def terminal_index_failure():
                try:
                    return run(principal, live, lambda: job_runtime.retry_or_fail_job(
                        None, job_id=live.job_id, project_id=live.project_id,
                        exc=OperationFailure(Failure("INDEX_INCOMPATIBLE", "indexing", "collection_validation",
                                                     "Incompatible index.", retryable=False)),
                        error_code="INDEXING_FAILED", fallback_message="Indexing failed.",
                    ))
                except job_runtime.WorkerTaskFailedError as exc:
                    assert exc.recording_error is None
                    return "recorded"

            def competing_completion():
                from fastapi import HTTPException
                try:
                    return run(principal, live, lambda: job_runtime.complete_indexed_job(
                        live.job_id, live.project_id, Status.PARTIAL_READY,
                    ))
                except HTTPException as exc:
                    assert exc.status_code == 409
                    return "rejected"
                except authority.ExecutionRejected as exc:
                    assert exc.failure.code in {"STALE_EXECUTION", "EXECUTION_PHASE_MISMATCH"}
                    return "rejected"

            other = (competing_completion if competitor == "completion" else terminal_index_failure
                     if competitor == "failure" else lambda: usage_reconciliation.reconcile_failed_reservation(
                         live.reservation_id, owner_user_id=live.user_id,
                     ))
            race(terminal_index_failure, other, normalize_rejections=False)
            with database() as session:
                job = session.get(IngestionJob, live.job_id)
                reservation = session.get(AnalysisReservation, live.reservation_id)
                entitlement = session.get(UserEntitlement, live.user_id)
                assert job.lease_expires_at is None and job.completed_at is not None
                if job.status == "PARTIAL_READY":
                    assert competitor == "completion" and reservation.state == "completed"
                    assert (entitlement.reserved, entitlement.consumed) == (0, 1)
                    assert session.get(Project, live.project_id).status == "partial_ready"
                else:
                    assert job.status == "FAILED" and job.error_code == "INDEX_INCOMPATIBLE"
                    assert session.get(Project, live.project_id).status == "failed"
                    assert reservation.state == ("needs_reconciliation" if competitor == "completion" else "failed")
                    assert (entitlement.reserved, entitlement.consumed) == (int(competitor == "completion"), 0)
                terminal_events = session.scalars(select(UsageEvent).where(
                    UsageEvent.reference_id == live.reservation_id,
                    UsageEvent.kind.in_(("analysis_failed", "analysis_completed")),
                )).all()
                assert len(terminal_events) == int(reservation.state in ("failed", "completed"))
                assert session.scalar(select(ProviderOperation.id).where(
                    ProviderOperation.reservation_id == live.reservation_id,
                )) is None
                assert session.get(BudgetAccount, live.user_id).reserved_usd == 0

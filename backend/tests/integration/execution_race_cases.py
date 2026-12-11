"""Execution races run by the existing disposable PostgreSQL account gate."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from threading import Barrier

from celery.exceptions import Reject
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.access import current_principal
from app.db.models.account import (
    AnalysisReservation, BudgetAccount, DispatchOutbox, ProviderOperation, UsageEvent, UserEntitlement,
)
from app.db.models.ingestion_job import IngestionJob
from app.db.models.project import Project
from app.db.repositories import storage_repository as storage
from app.db.repositories.job_repository import JobRepository
from app.extraction import accounting
from app.models.rag import OwnedIndexChunk
from app.models.video import VideoMetadata
from app.schemas.ingestion import IngestionJobStatus as Status
from app.services.account_usage import reserve
from app.services import execution_authority as authority
from app.workers import job_runtime, owned_execution
from tests.unit.test_account_entitlements import account, project
from tests.unit.test_bounded_extraction import URL, OTHER, settings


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

    def handoff(principal, claim):
        def write():
            job_runtime.transition_job(claim.job_id, Status.EXTRACTING_TRANSCRIPT)
            job_runtime.transition_job(claim.job_id, Status.CHUNKING)
            owned_execution.queue_index(claim.reservation_id, claim.job_id)
        run(principal, claim, write)

    def revoke(claim):
        with database() as session:
            return authority.invalidate_execution(session, claim)

    with monkeypatch.context() as patch:
        for module in (owned_execution, storage, job_runtime):
            patch.setattr(module, "database_session", database)
        patch.setattr(owned_execution, "get_settings", lambda: config)
        patch.setattr("app.workers.dispatch_outbox.dispatch", lambda **_: 1)
        patch.setattr("app.services.provider_admission.paid_configuration", lambda *_: Decimal(".01"))
        patch.setattr(accounting, "configuration", lambda _: None)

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

        for boundary in ("provider", "source"):
            principal, identity = prepare()
            live = worker("extraction", identity)

            def write():
                if boundary == "provider":
                    with database() as session:
                        return accounting.admit(session, principal, live.project_id, "content_1", URL, "youtube",
                                                "metadata", settings=config, rate=False)
                return storage.upsert_video_metadata(live.project_id, VideoMetadata(
                    platform="youtube", slot="content_1", url=URL, views=12,
                ))

            result, invalidated = race(lambda: run(principal, live, write), lambda: revoke(live))
            assert invalidated
            with database() as session:
                assert session.get(IngestionJob, live.job_id).status == "FAILED"
                assert session.get(AnalysisReservation, live.reservation_id).state == "processing"
                assert session.get(UserEntitlement, principal.user_id).reserved == 1
                assert session.get(Project, live.project_id).status == "created"
                if boundary == "provider":
                    operations = session.scalars(select(ProviderOperation).where(
                        ProviderOperation.reservation_id == live.reservation_id)).all()
                    assert [row.state for row in operations] == (["admitted"] if result else [])
                    assert session.get(BudgetAccount, principal.user_id).reserved_usd == (Decimal(".01") if result else 0)
                else:
                    assert bool(storage.get_video_by_project_slot(live.project_id, "content_1")) == bool(result)

        principal, identity = prepare()
        handoff(principal, worker("extraction", identity))
        live = worker("index", identity)

        def publish(as_claim):
            chunk = OwnedIndexChunk(
                chunk_id=f"chunk-{as_claim.generation}", project_id=live.project_id,
                platform="youtube", source_type="metadata", chunk_index=0, text="Fixture",
                content_hash="fixture", citation_label="Fixture", qdrant_point_id=f"point-{as_claim.generation}",
                publication_id=as_claim.publication_id,
            )
            return run(principal, as_claim, lambda: storage.publish_rag_index(live.project_id, [chunk], []))

        assert race(lambda: publish(live), lambda: publish(replace(live, generation=live.generation - 1))) == [True, False]
        assert [row["publication_id"] for row in storage.get_rag_chunks(live.project_id)] == [live.publication_id]

        for slot, url in (("content_1", URL), ("content_2", OTHER)):
            storage.upsert_video_metadata(live.project_id, VideoMetadata(
                platform="youtube", slot=slot, url=url, views=12, extraction_status="partial",
            ))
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

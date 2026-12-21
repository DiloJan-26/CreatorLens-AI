"""Real PostgreSQL maintenance races for the disposable Backend CI gate."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.access import current_principal
from app.db.models.account import AnalysisReservation, BudgetAccount, DispatchOutbox, ProviderOperation, UsageEvent, UserEntitlement
from app.db.models.ingestion_job import IngestionJob
from app.db.models.maintenance import MaintenanceClaim
from app.db.models.project import Project
from app.db.repositories.job_repository import JobRepository
from app.extraction import accounting
from app.services import account_usage, execution_authority as authority, execution_recovery as execution
from app.services import maintenance_coordination as coordination, usage_reconciliation as financial
from app.workers import dispatch_outbox as relay
from app.workers.celery_app import celery_app
from tests.integration.execution_race_cases import extraction_capacity_rows
from tests.unit.test_account_entitlements import account, project
from tests.unit.test_bounded_extraction import OTHER, URL, settings


def admit_maintenance_metadata(session, principal, project_id, config):
    counted = extraction_capacity_rows(session)
    limit = config.extraction_max_concurrent_operations
    assert len(counted) < limit, (
        "Shared fixture contamination before maintenance late-response admission: "
        f"{len(counted)} counted extraction operations, limit={limit}; "
        f"operation, kind, state, project, reservation, job and job status: {counted!r}"
    )
    identifier = accounting.admit(session, principal, project_id, "content_1", URL, "youtube",
                                  "metadata", settings=config, rate=False)
    accounting.claim(session, identifier, principal)
    return identifier


def verify_maintenance_races(engine, monkeypatch):
    config = settings()

    @contextmanager
    def database():
        with Session(engine) as session, session.begin():
            yield session

    def race(left, right):
        barrier = Barrier(2)

        def synchronized(operation):
            barrier.wait(timeout=10)
            return operation()

        with ThreadPoolExecutor(max_workers=2) as executor:
            return list(executor.map(synchronized, (left, right)))

    def prepare(*, expired=False):
        with database() as session:
            principal = account(session)
            value = project(session, principal)
            source = session.get(Project, value)
            source.content_1_url, source.content_2_url = URL, OTHER
            held, _ = account_usage.reserve(session, principal, value, str(uuid4()))
            job = JobRepository(session).create(value)
            held.job_id = job.id
            authority.initialize_deadlines(session, job, config)
            if expired:
                job.lease_expires_at = authority.database_now(session) - timedelta(seconds=1)
            session.add(DispatchOutbox(id=job.id, reservation_id=held.id, task_name=relay.TASK_NAMES["extraction"],
                                       argument=job.id, state="pending"))
            return principal, value, held.id, job.id

    with monkeypatch.context() as patch:
        for module in (coordination, execution, financial, relay):
            patch.setattr(module, "database_session", database)
        patch.setattr(relay, "get_settings", lambda: config)
        patch.setattr(accounting, "configuration", lambda _: None)
        patch.setattr("app.services.provider_admission.paid_configuration", lambda *_: Decimal(".01"))

        outcomes = race(lambda: coordination.acquire("maintenance-race"), lambda: coordination.acquire("maintenance-race"))
        assert sorted(status for _, status in outcomes) == ["acquired", "busy"]
        old = next(lease for lease, _ in outcomes if lease is not None)
        with database() as session:
            session.get(MaintenanceClaim, old.scope).lease_until = authority.database_now(session) - timedelta(seconds=1)
        finished, (new, status) = race(
            lambda: coordination.finish(old, cooldown_seconds=60), lambda: coordination.acquire(old.scope),
        )
        assert finished is False and status == "acquired" and new.replaced_abandoned and old.token != new.token
        assert not coordination.checkpoint(old, "execution", "expired")
        assert coordination.active(new) and coordination.finish(new, cooldown_seconds=60)
        assert coordination.acquire(new.scope) == (None, "cooldown")

        principal, _, reservation_id, job_id = prepare(expired=True)
        recovered = race(
            lambda: execution.recover_job(job_id, owner_user_id=principal.user_id),
            lambda: execution.recover_job(job_id),
        )
        assert sorted(item.action for item in recovered) == ["closed", "unchanged"]
        with database() as session:
            assert session.get(IngestionJob, job_id).execution_generation == 1
            assert session.get(DispatchOutbox, job_id).state == "closed"
            entitlement = session.get(UserEntitlement, principal.user_id)
            assert entitlement.reserved == 1
            entitlement.consumed = 4
            another = project(session, principal)

        def admission():
            try:
                with database() as session:
                    return account_usage.reserve(session, principal, another, "capacity-after-maintenance")[0].id
            except HTTPException as exc:
                assert exc.status_code == 403
                return None

        settlement, admitted = race(
            lambda: financial.reconcile_failed_reservation(reservation_id, owner_user_id=principal.user_id),
            admission,
        )
        assert settlement.credits_released == 1
        if admitted is None:
            assert admission() is not None
        with database() as session:
            assert session.get(AnalysisReservation, reservation_id).state == "failed"
            entitlement = session.get(UserEntitlement, principal.user_id)
            assert (entitlement.reserved, entitlement.consumed, entitlement.granted) == (1, 4, 5)
            assert session.get(BudgetAccount, principal.user_id).reserved_usd == 0

        principal, source, reservation_id, job_id = prepare()
        token = current_principal.set(principal)
        try:
            with database() as session:
                claim = authority.claim_phase(session, session.get(IngestionJob, job_id),
                                              session.get(AnalysisReservation, reservation_id), "extraction", config, job_id)
            with authority.execution_scope(claim):
                with database() as session:
                    identifier = admit_maintenance_metadata(session, principal, source, config)
        finally:
            current_principal.reset(token)
        with database() as session:
            assert authority.invalidate_execution(session, claim)
            session.get(ProviderOperation, identifier).created_at = authority.database_now(session) - timedelta(hours=1)

        def late_evidence():
            with database() as session:
                return accounting.settle_outcome(session, identifier, "completed", response_status=200,
                                                 verified_duration=30, require_live_result=True)

        marker, late = race(
            lambda: financial.reconcile_provider_operation(identifier, owner_user_id=principal.user_id, review_seconds=600),
            late_evidence,
        )
        assert marker.decision in {"unchanged", "uncertain"}
        assert (late.decision, late.capacity_released, late.response_accepted) == ("recorded", True, False)
        with database() as session:
            assert session.get(IngestionJob, job_id).status == "FAILED"
            assert session.get(ProviderOperation, identifier).state == "completed"
            assert session.scalar(select(UsageEvent.id).where(
                UsageEvent.event_key == "provider_confirmed_outcome:" + identifier,
            )) is not None
            assert session.get(UserEntitlement, principal.user_id).reserved == 1
            assert session.get(BudgetAccount, principal.user_id).reserved_usd == Decimal(".01")

        credits = race(
            lambda: financial.reconcile_failed_reservation(reservation_id, owner_user_id=principal.user_id),
            lambda: financial.reconcile_failed_reservation(reservation_id, owner_user_id=principal.user_id),
        )
        assert sum(decision.credits_released for decision in credits) == 1
        with database() as session:
            assert session.get(AnalysisReservation, reservation_id).state == "failed"
            assert session.get(UserEntitlement, principal.user_id).reserved == 0
            assert session.get(BudgetAccount, principal.user_id).reserved_usd == Decimal(".01")
            assert session.get(ProviderOperation, identifier).state == "completed"
            assert len(session.scalars(select(UsageEvent).where(
                UsageEvent.reference_id == reservation_id,
                UsageEvent.kind == "automatic_credit_release",
            )).all()) == 1

        principal, _, reservation_id, job_id = prepare()
        calls = []
        patch.setattr(celery_app, "send_task", lambda *_, **kwargs: calls.append(kwargs))
        claim, _ = coordination.acquire("dispatch-race")
        maintained, ordinary = race(
            lambda: relay.publish_outbox_item(job_id, config, owner_user_id=principal.user_id,
                                             before_send=lambda: coordination.active(claim)),
            lambda: relay.dispatch(only_id=job_id),
        )
        assert maintained.acknowledged + ordinary == 1
        assert len(calls) == 1 and calls[0]["task_id"] == job_id
        assert coordination.finish(claim, cooldown_seconds=60)
        with database() as session:
            outbox = session.get(DispatchOutbox, job_id)
            assert (outbox.state, outbox.attempts, outbox.reservation_id) == ("sent", 1, reservation_id)
            assert session.get(IngestionJob, job_id).status == "PENDING"

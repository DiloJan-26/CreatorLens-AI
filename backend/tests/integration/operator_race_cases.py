"""Real PostgreSQL operator races for the existing disposable CI gate."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.access import current_principal
from app.db.models.account import AppUser, AnalysisReservation, BudgetAccount, DispatchOutbox, ProviderOperation, UsageEvent, UserEntitlement
from app.db.models.evidence_chunk import EvidenceChunk
from app.db.models.ingestion_job import IngestionJob
from app.db.models.project import Project
from app.db.repositories import storage_repository as storage
from app.db.repositories.job_repository import JobRepository
from app.extraction import accounting
from app.models.rag import RagChunk
from app.rag.index_compatibility import point_payload
from app.schemas.ingestion import IngestionJobStatus as Status
from app.services import account_usage, execution_authority as authority, execution_recovery as recovery
from app.services import operator_credit as credit, usage_reconciliation as reconciliation, vector_maintenance as vectors
from app.services.hash_service import hash_payload
from app.services.operator_access import Operator, OperatorDenied
from app.workers import job_runtime
from tests.extraction_receipt_fixtures import owned_chunk, persist_slot
from tests.unit.test_account_entitlements import account, project
from tests.unit.test_bounded_extraction import OTHER, URL, settings


def verify_operator_races(engine, monkeypatch):
    config = settings()

    @contextmanager
    def database():
        with Session(engine) as session, session.begin():
            yield session

    def race(left, right):
        barrier = Barrier(2)

        def run(operation):
            barrier.wait(timeout=10)
            return operation()

        with ThreadPoolExecutor(max_workers=2) as executor:
            return list(executor.map(run, (left, right)))

    def owned(principal, claim, operation):
        token = current_principal.set(principal)
        try:
            with authority.execution_scope(claim):
                return operation()
        finally:
            current_principal.reset(token)

    def prepare():
        with database() as session:
            principal = account(session)
            project_id = project(session, principal)
            model = session.get(Project, project_id)
            model.content_1_url, model.content_2_url = URL, OTHER
            reservation, _ = account_usage.reserve(session, principal, project_id, str(uuid4()))
            job = JobRepository(session).create(project_id)
            reservation.job_id = job.id
            authority.initialize_deadlines(session, job, config)
            session.add(DispatchOutbox(id=job.id, reservation_id=reservation.id, argument=job.id,
                                       task_name="creatorlens.ingest_project"))
            session.flush()
            active = authority.claim_phase(session, job, reservation, "extraction", config, job.id)
            return principal, active

    def close(principal, claim):
        with database() as session:
            assert authority.invalidate_execution(session, claim)
            session.get(AnalysisReservation, claim.reservation_id).state = "needs_reconciliation"

    def to_index(principal, claim):
        for slot in ("content_1", "content_2"):
            owned(principal, claim, lambda: persist_slot(claim.project_id, slot))
        with database() as session:
            job = JobRepository(session).get_for_update(claim.job_id)
            reservation = session.get(AnalysisReservation, claim.reservation_id)
            JobRepository(session).transition(job.id, Status.EXTRACTING_TRANSCRIPT)
            JobRepository(session).transition(job.id, Status.CHUNKING)
            job.extraction_generation = claim.generation
            job.lease_expires_at = None
            identifier = f"index:{job.id}"
            session.add(DispatchOutbox(id=identifier, reservation_id=reservation.id, argument=job.id,
                                       task_name="creatorlens.index_project"))
            session.flush()
            return authority.claim_phase(session, job, reservation, "index", config, identifier)

    def apply(principal, claim, token):
        return credit.apply_credit(operator, claim.reservation_id, principal.user_id, token,
                                   action=credit.ACTION, confirmation=credit.ACTION, reason=credit.REASON)

    def safe_apply(principal, claim, token):
        try:
            return apply(principal, claim, token)["credit_delta"]
        except OperatorDenied as exc:
            assert str(exc) in {"STALE_PREVIEW", "CREDIT_RELEASE_DENIED"}
            return 0

    def assert_credit(principal, claim, *, released, audit):
        with database() as session:
            held = session.get(AnalysisReservation, claim.reservation_id)
            assert held.state == ("failed" if released else "needs_reconciliation")
            assert session.get(UserEntitlement, principal.user_id).reserved == (0 if released else 1)
            existing = session.scalar(select(func.count()).select_from(UsageEvent).where(
                UsageEvent.event_key == f"{credit.AUDIT_KIND}:{held.id}",
            ))
            assert existing == int(audit)

    with monkeypatch.context() as patch:
        for module in (credit, vectors, reconciliation, storage, job_runtime, recovery):
            patch.setattr(module, "database_session", database)
        patch.setattr(vectors, "get_settings", lambda: SimpleNamespace(qdrant_url="https://synthetic.example",
                                                                     qdrant_collection="isolated"))
        patch.setattr(vectors, "get_qdrant_client", lambda: pytest_fail_protected())
        patch.setattr(accounting, "configuration", lambda _: None)
        patch.setattr("app.services.provider_admission.paid_configuration", lambda *_: Decimal(".01"))
        with database() as session:
            admin = account(session)
            session.get(AppUser, admin.user_id).role = "admin"
        operator = Operator(admin, int(datetime.now(UTC).timestamp()) + 900, b"isolated-operator-test" * 2, "pg-fixture")

        principal, claim = prepare()
        close(principal, claim)
        token = credit.preview_credit(operator, claim.reservation_id, principal.user_id)["preview"]
        duplicate = race(lambda: apply(principal, claim, token), lambda: apply(principal, claim, token))
        assert sorted(item["credit_delta"] for item in duplicate) == [0, 1]
        assert len({item["audit_id"] for item in duplicate}) == 1
        assert_credit(principal, claim, released=True, audit=True)

        principal, claim = prepare()
        close(principal, claim)
        token = credit.preview_credit(operator, claim.reservation_id, principal.user_id)["preview"]
        manual, automatic = race(
            lambda: safe_apply(principal, claim, token),
            lambda: reconciliation.reconcile_failed_reservation(claim.reservation_id, owner_user_id=principal.user_id),
        )
        assert manual + automatic.credits_released == 1
        assert_credit(principal, claim, released=True, audit=bool(manual))

        principal, claim = prepare()

        def status_200():
            with database() as session:
                identifier = accounting.admit(session, principal, claim.project_id, "content_1", URL, "youtube",
                                              "metadata", settings=config, rate=False)
                accounting.claim(session, identifier, principal)
                assert accounting.finish(session, identifier, "completed", response_status=200, verified_duration=30)
                return identifier

        identifier = owned(principal, claim, status_200)
        close(principal, claim)
        token = credit.preview_credit(operator, claim.reservation_id, principal.user_id)["preview"]

        def late_conflict():
            with database() as session:
                return accounting.settle_outcome(session, identifier, "completed", response_status=206)

        manual, conflict = race(lambda: safe_apply(principal, claim, token), late_conflict)
        assert conflict.decision == "conflict"
        assert_credit(principal, claim, released=bool(manual), audit=bool(manual))
        with database() as session:
            assert session.get(ProviderOperation, identifier).provider_details["response_status"] == 200
            assert session.get(BudgetAccount, principal.user_id).reserved_usd == Decimal(".01")

        principal, claim = prepare()
        close(principal, claim)
        with database() as session:
            session.get(UserEntitlement, principal.user_id).consumed = 4
            next_project = project(session, principal)
        token = credit.preview_credit(operator, claim.reservation_id, principal.user_id)["preview"]

        def admit_next():
            try:
                with database() as session:
                    return account_usage.reserve(session, principal, next_project, "after-operator-review")[0].id
            except HTTPException as exc:
                assert exc.status_code == 403
                return None

        manual, admitted = race(lambda: safe_apply(principal, claim, token), admit_next)
        assert manual == 1 and (admitted or admit_next())
        with database() as session:
            held = session.get(UserEntitlement, principal.user_id)
            assert (held.granted, held.reserved, held.consumed) == (5, 1, 4)
            assert session.get(AnalysisReservation, claim.reservation_id).state == "failed"

        principal, extraction = prepare()
        claim = to_index(principal, extraction)
        chunk = owned_chunk(claim)
        scope_args = (principal.user_id, claim.project_id, claim.job_id, claim.generation, claim.publication_id)
        target = vectors._target(*scope_args)
        # Even a correctly signed test ticket cannot authorize a live generation.
        vector_ticket = operator.issue(vectors.ACTION, target, "synthetic", datetime.now(UTC),
                                       selection=[{"id": chunk.qdrant_point_id}])["preview"]

        def delete_protected():
            try:
                vectors.apply_vectors(operator, *scope_args, vector_ticket, confirmation=vectors.ACTION)
            except OperatorDenied as exc:
                assert str(exc) == "STALE_OR_PROTECTED_VECTOR_PREVIEW"
                return False
            raise AssertionError("Protected vectors entered cleanup.")

        published, deleted = race(
            lambda: owned(principal, claim, lambda: storage.publish_rag_index(claim.project_id, [chunk], [])),
            delete_protected,
        )
        assert published is True and deleted is False
        owned(principal, claim, lambda: job_runtime.transition_job(claim.job_id, Status.INDEXING))
        denied = credit.preview_credit(operator, claim.reservation_id, principal.user_id)
        assert not denied["permitted"]
        token = operator.issue(credit.ACTION, {"reservation_id": claim.reservation_id, "owner_id": principal.user_id},
                               denied["fingerprint"], datetime.now(UTC))["preview"]
        manual, _ = race(
            lambda: safe_apply(principal, claim, token),
            lambda: owned(principal, claim, lambda: job_runtime.complete_indexed_job(
                claim.job_id, claim.project_id, Status.PARTIAL_READY,
            )),
        )
        assert manual == 0
        with database() as session:
            job = session.get(IngestionJob, claim.job_id)
            assert job.status == "PARTIAL_READY" and job.index_publication_digest
            assert session.get(UserEntitlement, principal.user_id).consumed == 1
            assert session.get(EvidenceChunk, chunk.chunk_id).publication_id == claim.publication_id

        principal, extraction = prepare()
        claim = to_index(principal, extraction)
        scope_args = (principal.user_id, claim.project_id, claim.job_id, claim.generation, claim.publication_id)
        target = vectors._target(*scope_args)
        vector_ticket = operator.issue(vectors.ACTION, target, "synthetic", datetime.now(UTC),
                                       selection=[{"id": str(uuid4())}])["preview"]
        with database() as session:
            session.get(IngestionJob, claim.job_id).lease_expires_at = authority.database_now(session) - timedelta(seconds=1)
        recovered, deleted = race(lambda: recovery.recover_job(claim.job_id, settings=config), delete_protected)
        assert recovered.action == "index_requeued" and deleted is False
        with database() as session:
            assert session.get(IngestionJob, claim.job_id).status == "CHUNKING"
            assert session.scalar(select(UsageEvent.id).where(UsageEvent.kind == vectors.INTENT).limit(1)) is None

        principal, extraction = prepare()
        claim = to_index(principal, extraction)
        point = owned_chunk(claim)
        close(principal, claim)
        with database() as session:
            other = project(session, account(session))
        target = vectors._target(principal.user_id, claim.project_id, claim.job_id,
                                 claim.generation, claim.publication_id)
        patch.setattr(vectors, "database_now", lambda session: authority.database_now(session) + timedelta(days=2))
        records = [SimpleNamespace(payload=point_payload(point), id=point.qdrant_point_id)]
        with database() as session:
            state = vectors._state(session, target)
            selection = vectors._points(session, target, state, records)
            assert selection[0]["reason"] == "eligible"
        token = operator.issue(vectors.ACTION, target, hash_payload([state, selection]),
                               datetime.now(UTC), selection=selection)["preview"]
        ticket = operator.ticket(token, vectors.ACTION, target)
        other_link = RagChunk(**{**point.model_dump(exclude={"publication_id"}), "chunk_id": str(uuid4()),
                                 "project_id": other, "content_id": None})

        def authorize_retirement():
            try:
                intent, _ = vectors._record_intent(operator, target, ticket, records)
                return bool(intent)
            except OperatorDenied as exc:
                assert str(exc) == "STALE_OR_PROTECTED_VECTOR_PREVIEW"
                return False

        def cross_project_link():
            try:
                return storage.publish_rag_index(other, [other_link], [])
            except ValueError as exc:
                assert str(exc) == "Retired vector links cannot be published."
                return False

        retired, linked = race(authorize_retirement, cross_project_link)
        assert retired != linked
        with database() as session:
            assert bool(session.get(EvidenceChunk, other_link.chunk_id)) == linked
            assert bool(session.scalar(select(UsageEvent.id).where(
                UsageEvent.event_key == f"{vectors.INTENT}:{ticket['id']}",
            ))) == retired


def pytest_fail_protected():
    raise AssertionError("A protected namespace must not access Qdrant.")

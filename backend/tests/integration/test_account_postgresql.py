"""Real concurrency gate; only the existing disposable GitHub PostgreSQL is allowed."""
import os
from pathlib import Path
from uuid import uuid4
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import pytest
from sqlalchemy import create_engine,text,select,inspect
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from alembic import command
from alembic.config import Config
from fastapi import HTTPException


def test_disposable_account_migration_and_last_credit_race(monkeypatch):
    from app.core.config import get_settings
    settings=get_settings();url=settings.sqlalchemy_database_url(test=True)
    if os.environ.get("GITHUB_ACTIONS")!="true" or not url:pytest.skip("Disposable PostgreSQL ownership/concurrency gate runs in GitHub Actions; not executed locally.")
    parsed=make_url(url)
    if parsed.host not in {"localhost","127.0.0.1"} or parsed.database!="creatorlens_test" or url==settings.sqlalchemy_database_url():pytest.fail("Only the disposable test database is permitted.")
    schema="account_test_"+uuid4().hex
    engine=create_engine(url)
    root=Path(__file__).parents[2];config=Config(str(root/"alembic.ini"));config.set_main_option("script_location",str(root/"alembic"));config.cmd_opts=Namespace(x=["database=test"])
    try:
        with engine.begin() as connection:connection.execute(text("CREATE SCHEMA "+schema))
        with engine.connect() as connection:
            connection.execute(text("SET search_path TO "+schema));connection.commit();config.attributes["connection"]=connection
            command.upgrade(config,"20261113_0011")
            historical=str(uuid4())
            connection.execute(text("INSERT INTO projects (id,content_1_url,content_2_url,content_1_platform,content_2_platform,status,created_at,updated_at) VALUES (:id,'one','two','youtube','youtube','ready',now(),now())"),{"id":historical})
            from app.db.repositories.llm_run_repository import LlmRunRepository
            with Session(connection) as legacy:
                diagnostic=LlmRunRepository(legacy).start(project_id=None,llm_provider="gemini",llm_model="fixture",prompt_name="diagnostic_generation",prompt_version="1",operation_type="diagnostic_generation",execution_mode="offline_fixture",provider_invocation_count=0)
                diagnostic_id=diagnostic.id;legacy.commit()
            connection.commit();command.upgrade(config,"20261114_0013")
            legacy_user=str(uuid4())
            connection.execute(text("INSERT INTO app_users (id,status,role,created_at,updated_at) VALUES (:id,'active','user',now(),now())"),{"id":legacy_user})
            connection.execute(text("INSERT INTO user_entitlements (user_id,granted,consumed,reserved) VALUES (:id,5,2,0)"),{"id":legacy_user})
            connection.commit();command.upgrade(config,"20261115_0014")
            historical_job = str(uuid4())
            connection.execute(text(
                "INSERT INTO ingestion_jobs (id,project_id,status,retry_count,created_at,updated_at,completed_at) "
                "VALUES (:job,:project,'READY',2,now(),now(),now())"
            ), {"job": historical_job, "project": historical})
            connection.commit();command.upgrade(config,"head")
            assert tuple(connection.execute(text("SELECT granted,consumed,reserved FROM user_entitlements WHERE user_id=:id"),{"id":legacy_user}).one())==(5,2,0)
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar()=="20261214_0019"
            assert next(col for col in inspect(connection).get_columns("analysis_reservations")
                        if col["name"] == "archived_at")["nullable"]
            assert inspect(connection).has_table("maintenance_claims")
            assert connection.execute(text("SELECT COUNT(*) FROM extraction_receipts")).scalar_one() == 0
            assert connection.execute(text(
                "SELECT extraction_generation FROM ingestion_jobs WHERE id=:job"
            ), {"job": historical_job}).scalar_one() is None
            assert "next_attempt_at" in {col["name"] for col in inspect(connection).get_columns("dispatch_outbox")}
            assert connection.execute(text(
                "SELECT index_publication_digest FROM ingestion_jobs WHERE id=:job"
            ), {"job": historical_job}).scalar_one() is None
            assert connection.execute(text(
                "SELECT status,retry_count,execution_generation,lease_expires_at,execution_deadline_at "
                "FROM ingestion_jobs WHERE id=:job"
            ), {"job": historical_job}).one() == ("READY", 2, 0, None, None)
            connection.commit();command.downgrade(config,"20261115_0014")
            assert not inspect(connection).has_table("maintenance_claims")
            assert "archived_at" not in {col["name"] for col in inspect(connection).get_columns("analysis_reservations")}
            assert "next_attempt_at" not in {col["name"] for col in inspect(connection).get_columns("dispatch_outbox")}
            assert not inspect(connection).has_table("extraction_receipts")
            assert "index_publication_digest" not in {column["name"] for column in inspect(connection).get_columns("ingestion_jobs")}
            assert "execution_generation" not in {column["name"] for column in inspect(connection).get_columns("ingestion_jobs")}
            connection.commit();command.upgrade(config,"head")
            assert connection.execute(text("SELECT owner_user_id FROM projects WHERE id=:id"),{"id":historical}).scalar() is None
            assert connection.execute(text("SELECT COUNT(*) FROM llm_runs WHERE id=:id AND project_id IS NULL"),{"id":diagnostic_id}).scalar()==1
            assert inspect(connection).has_table("semantic_snapshots") and inspect(connection).has_table("cost_events")
            columns={c["name"]:c for c in inspect(connection).get_columns("provider_operations")}
            assert all(columns[name]["nullable"] for name in ("operation_key","billing_pool","reserved_quantity","provider_details"))
            connection.commit()
        # Independent connections, same isolated schema; SQL row locks are genuinely exercised.
        from app.core.identity import Principal
        from app.core.access import provision,current_principal
        from app.db.models.account import UserEntitlement,AnalysisReservation,UsageEvent
        from app.db.repositories.project_repository import ProjectRepository
        from app.services.account_usage import reserve
        principal=Principal(str(uuid4()),str(uuid4()),1)
        scoped=create_engine(url,connect_args={"options":"-csearch_path="+schema})
        try:
            signup_barrier=Barrier(2)
            def signup(_):
                with Session(scoped) as session,session.begin():
                    signup_barrier.wait(timeout=10);provision(session,principal)
            with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(signup,[1,2]))
            with Session(scoped) as session,session.begin():
                provision(session,principal);ent=session.get(UserEntitlement,principal.user_id);ent.consumed=4
                handle=current_principal.set(principal)
                try:
                    project=ProjectRepository(session).create(project_id=str(uuid4()),content_1_url="one",content_2_url="two",content_1_platform="youtube",content_2_platform="youtube",status="created")["project_id"]
                finally:current_principal.reset(handle)
            barrier=Barrier(2)
            def attempt(i):
                try:
                    with Session(scoped) as session,session.begin():
                        barrier.wait(timeout=10)
                        value,_=reserve(session,principal,project,"concurrent-"+str(i))
                        return value.id
                except HTTPException as exc:return exc.status_code
            with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(attempt,[1,2]))
            assert sum(isinstance(r,str) for r in results)==1 and 409 in results
            with Session(scoped) as session:
                value=session.get(UserEntitlement,principal.user_id)
                assert value.consumed==4 and value.reserved==1
                assert len(session.scalars(select(AnalysisReservation).where(AnalysisReservation.user_id==principal.user_id)).all())==1
                assert len(session.scalars(select(UsageEvent).where(UsageEvent.user_id==principal.user_id,UsageEvent.kind=="lifetime_grant")).all())==1
            _verify_extraction_admission_race(scoped,principal,project,monkeypatch)
            _verify_historical_source_admission_race(scoped, monkeypatch)
            from tests.integration.test_source_recovery import verify_source_recovery_races
            from tests.integration.test_assistant_submissions import verify_assistant_submission_races
            verify_assistant_submission_races(scoped)
            verify_source_recovery_races(scoped, monkeypatch)
            from tests.integration.test_administrative_provider_recovery import verify_administrative_recovery_races
            verify_administrative_recovery_races(scoped, monkeypatch)
            from tests.integration.test_legacy_reconciliation import verify_legacy_reconciliation_races
            verify_legacy_reconciliation_races(scoped, monkeypatch)
            from tests.integration.test_independent_extraction_cache import verify_metadata_checkpoint_races
            verify_metadata_checkpoint_races(scoped, monkeypatch)
            _verify_configured_grants_and_parallel_admission(scoped,monkeypatch)
            _verify_automatic_completion_race(scoped,monkeypatch)
            _verify_conflicting_terminal_transitions(scoped,monkeypatch)
            from tests.integration.execution_race_cases import verify_execution_races
            verify_execution_races(scoped, monkeypatch)
            from tests.integration.maintenance_race_cases import verify_maintenance_races
            verify_maintenance_races(scoped, monkeypatch)
            from tests.integration.operator_race_cases import verify_operator_races
            verify_operator_races(scoped, monkeypatch)
            _verify_evaluation_publication_race(scoped,monkeypatch)
            _verify_index_publication_race(scoped, project, monkeypatch)
        finally:scoped.dispose()
    finally:
        # The generated schema is verified before removing only isolated test resources.
        assert schema.startswith("account_test_") and len(schema)==45
        with engine.begin() as connection:connection.execute(text("DROP SCHEMA "+schema+" CASCADE"))
        engine.dispose()


def _verify_historical_source_admission_race(engine, monkeypatch):
    from contextlib import contextmanager
    from app.db.models.account import AnalysisReservation, DispatchOutbox, ProviderOperation
    from app.db.models.ingestion_job import IngestionJob
    from app.services import admitted_ingestion
    from app.services.account_usage import balance
    from app.workers import dispatch_outbox
    from tests.integration.execution_race_cases import extraction_capacity_rows
    from tests.integration.test_historical_source_admission import (
        ALIAS, KEY, budget_totals, draft, historical_operation, owner_scope, project_rows,
    )
    from tests.unit.test_account_entitlements import account
    from tests.unit.test_bounded_extraction import settings

    @contextmanager
    def database():
        with Session(engine) as session, session.begin():
            yield session

    config = settings()
    with database() as session:
        original_capacity = extraction_capacity_rows(session)
        restricted_owner, other_owner = account(session), account(session)
        historical_operation(session, restricted_owner, config, verified=False)
        restricted, allowed = draft(session, restricted_owner, ALIAS), draft(session, other_owner, ALIAS)
        original_budgets = budget_totals(session)

    def attempt(owner, project_id, barrier):
        barrier.wait(timeout=10)
        with owner_scope(owner):
            try:
                return admitted_ingestion.start(project_id, KEY)
            except HTTPException as exc:
                return exc

    publications = []
    with monkeypatch.context() as patch:
        patch.setattr(admitted_ingestion, "database_session", database)
        patch.setattr(admitted_ingestion, "get_settings", lambda: config)
        patch.setattr(admitted_ingestion, "enforce_rate", lambda *_: None)
        patch.setattr(admitted_ingestion, "maintain_owner", lambda **_: None)
        patch.setattr(dispatch_outbox, "dispatch", lambda *, only_id: publications.append(only_id))
        barrier = Barrier(3)
        with ThreadPoolExecutor(max_workers=3) as pool:
            denied = pool.submit(attempt, restricted_owner, restricted, barrier)
            left = pool.submit(attempt, other_owner, allowed, barrier)
            right = pool.submit(attempt, other_owner, allowed, barrier)
            rejection, first, replay = denied.result(), left.result(), right.result()
        assert rejection.status_code == 409 and rejection.failure.code == "HISTORICAL_EXTRACTION_REVIEW"
        assert first.job_id == replay.job_id and first.project_id == replay.project_id == allowed
        assert publications == [first.job_id, first.job_id]
        with owner_scope(other_owner), pytest.raises(HTTPException, match="already active"):
            admitted_ingestion.start(allowed, "distinct-admission-key")

    with database() as session:
        for model in (AnalysisReservation, IngestionJob, ProviderOperation):
            assert project_rows(session, model, restricted) == []
        reservation, = project_rows(session, AnalysisReservation, allowed)
        job, = project_rows(session, IngestionJob, allowed)
        assert (reservation.job_id, job.id, job.status) == (first.job_id, first.job_id, "PENDING")
        assert session.scalars(select(DispatchOutbox.reservation_id).where(DispatchOutbox.argument == job.id)).all() == [reservation.id]
        assert project_rows(session, ProviderOperation, allowed) == []
        assert balance(session, restricted_owner.user_id)["reserved"] == 1
        assert balance(session, other_owner.user_id)["reserved"] == 1
        assert budget_totals(session) == original_budgets
        assert extraction_capacity_rows(session) == original_capacity


def _verify_extraction_admission_race(engine,principal,project_id,monkeypatch):
    """Same slot delivered concurrently: one durable admission and one USD reservation."""
    from datetime import date
    from decimal import Decimal
    from types import SimpleNamespace
    from app.db.models.account import AnalysisReservation,DispatchOutbox,ProviderOperation,BudgetAccount
    from app.db.models.project import Project
    from app.db.repositories.job_repository import JobRepository
    from app.extraction import accounting,policy
    from app.core.access import current_principal
    from app.services.execution_authority import claim_phase, execution_scope, initialize_deadlines
    s=SimpleNamespace(provider_emergency_stop=False,
        extraction_max_concurrent_operations=1,extraction_max_video_seconds=300,
        extraction_max_url_bytes=2048,extraction_max_response_bytes=16384,
        extraction_timeout_seconds=5,supadata_billing_tier="pro_monthly_prepaid",
        supadata_prepaid_verified=True,supadata_auto_recharge_disabled=True,
        supadata_api_key="offline-test-only",supadata_credit_pool="postgres-fixture-pool",
        supadata_credit_limit=1,supadata_transcript_mode="native",paid_requests_per_minute=1,
        provider_operation_ceiling_usd=".01",user_budget_usd="1",global_budget_usd="10")
    monkeypatch.setattr(accounting,"configuration",lambda settings:policy.configuration(settings))
    monkeypatch.setattr(policy,"observed_price",lambda *args:None)
    monkeypatch.setattr("app.services.provider_admission.paid_configuration", lambda *_: Decimal(".01"))
    with Session(engine) as session,session.begin():
        project=session.get(Project,project_id)
        project.content_1_url="https://www.youtube.com/watch?v=bounded_one"
        project.content_2_url="https://www.youtube.com/watch?v=bounded_two"
        reservation=session.scalar(select(AnalysisReservation).where(AnalysisReservation.project_id==project_id))
        job=JobRepository(session).create(project_id);reservation.job_id=job.id
        initialize_deadlines(session, job, s)
        session.add(DispatchOutbox(id=job.id,reservation_id=reservation.id,task_name="creatorlens.ingest_project",argument=job.id,state="pending"))
        execution = claim_phase(session, job, reservation, "extraction", s, job.id)
    barrier=Barrier(2)
    def admit(_):
        token = current_principal.set(principal)
        try:
            with execution_scope(execution), Session(engine) as session,session.begin():
                barrier.wait(timeout=10)
                return accounting.admit(session,principal,project_id,"content_1","https://www.youtube.com/watch?v=bounded_one","youtube","metadata",settings=s,rate=False)
        except HTTPException as exc:return exc.status_code
        finally:current_principal.reset(token)
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(admit,[1,2]))
    assert sum(isinstance(result,str) for result in results)==1 and 409 in results
    with Session(engine) as session:
        operations=session.scalars(select(ProviderOperation).where(ProviderOperation.project_id==project_id)).all()
        assert len(operations)==1 and operations[0].reserved_quantity==1
        assert operations[0].provider_details["estimated_cost_usd"] is None
        assert operations[0].provider_details["actual_billed_cost_usd"] is None
        assert session.get(BudgetAccount,principal.user_id).reserved_usd==Decimal(".01")
        assert session.get(BudgetAccount,"global").reserved_usd==Decimal(".01")
        assert operations[0].operation_key is not None

    # Destructive contraction refuses to discard any newly recorded provider history.
    import importlib.util
    from alembic.operations import Operations
    from alembic.migration import MigrationContext
    path=Path(__file__).parents[2]/"alembic/versions/20261114_0013_extraction_accounting.py"
    spec=importlib.util.spec_from_file_location("extraction_revision",path)
    revision=importlib.util.module_from_spec(spec);spec.loader.exec_module(revision)
    with engine.connect() as connection,connection.begin():
        with Operations.context(MigrationContext.configure(connection)):
            with pytest.raises(RuntimeError,match="history"):
                revision.downgrade()
        assert connection.execute(text("SELECT COUNT(*) FROM provider_operations WHERE operation_key IS NOT NULL")).scalar()==1


def _verify_configured_grants_and_parallel_admission(engine,monkeypatch):
    """Real PostgreSQL row locks permit the configured count without changing grants."""
    from app.core import config as settings_module
    from app.core.identity import Principal
    from app.core.access import provision,current_principal
    from app.db.models.account import UserEntitlement,UsageEvent
    from app.db.repositories.project_repository import ProjectRepository
    from app.services.account_usage import reserve
    with monkeypatch.context() as patch:
        configured=settings_module.Settings(_env_file=None,INITIAL_FREE_ANALYSES=7,CONCURRENT_ANALYSES_PER_USER=2)
        patch.setattr(settings_module,"get_settings",lambda:configured)
        principal=Principal(str(uuid4()),str(uuid4()),1)
        with Session(engine) as session,session.begin():
            provision(session,principal)
            handle=current_principal.set(principal)
            try:
                projects=[ProjectRepository(session).create(project_id=str(uuid4()),content_1_url="one",content_2_url="two",content_1_platform="youtube",content_2_platform="youtube",status="created")["project_id"] for _ in range(3)]
            finally:current_principal.reset(handle)
        barrier=Barrier(2)
        def attempt(index):
            with Session(engine) as session,session.begin():
                barrier.wait(timeout=10)
                return reserve(session,principal,projects[index],"parallel-"+str(index))[0].id
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(attempt,[0,1]))
        assert len(set(results))==2
        with Session(engine) as session,session.begin():
            assert session.get(UserEntitlement,principal.user_id).granted==7
            assert session.get(UserEntitlement,principal.user_id).reserved==2
            with pytest.raises(HTTPException):reserve(session,principal,projects[2],"parallel-third")
            provision(session,principal)
            events=session.scalars(select(UsageEvent).where(UsageEvent.user_id==principal.user_id,UsageEvent.kind=="lifetime_grant")).all()
            assert len(events)==1 and events[0].details["credits"]==7

    # Contraction cannot erase or misrepresent newly provisioned grants.
    from importlib.util import spec_from_file_location,module_from_spec
    from alembic.operations import Operations
    from alembic.migration import MigrationContext
    path=Path(__file__).parents[2]/"alembic/versions/20261115_0014_configurable_allowances.py"
    spec=spec_from_file_location("allowances_revision",path);revision=module_from_spec(spec);spec.loader.exec_module(revision)
    with engine.connect() as connection,connection.begin():
        with Operations.context(MigrationContext.configure(connection)):
            with pytest.raises(RuntimeError,match="Configured allowances"):
                revision.downgrade()


def _verify_automatic_completion_race(engine,monkeypatch):
    """Duplicate worker completions settle one credit using real row locks."""
    from contextlib import contextmanager
    from app.core.identity import Principal
    from app.core.access import provision,current_principal
    from app.db.models.account import UserEntitlement,AnalysisReservation,UsageEvent
    from app.db.models.project import Project
    from app.db.repositories.project_repository import ProjectRepository
    from app.db.repositories.job_repository import JobRepository
    from app.db.repositories.content_item_repository import ContentItemRepository
    from app.db.repositories.metadata_repository import MetadataRepository
    from app.models.video import VideoMetadata
    from app.schemas.ingestion import IngestionJobStatus
    from app.services.account_usage import reserve,complete_owned_analysis
    from app.workers import job_runtime
    principal=Principal(str(uuid4()),str(uuid4()),1)
    handle=current_principal.set(principal)
    try:
        with Session(engine) as session,session.begin():
            provision(session,principal)
            pid=ProjectRepository(session).create(project_id=str(uuid4()),content_1_url="one",content_2_url="two",content_1_platform="youtube",content_2_platform="youtube",status="indexing")["project_id"]
            reservation,_=reserve(session,principal,pid,"auto-completion-race")
            job=JobRepository(session).create(pid);reservation.job_id=job.id;job.status="INDEXING"
            job_id=job.id;reservation_id=reservation.id
            for slot in ("content_1","content_2"):
                item=ContentItemRepository(session).upsert(project_id=pid,slot=slot,platform="youtube",url=slot,extraction_status="partial",transcript_available=False,transcript_segment_count=0)
                MetadataRepository(session).create_snapshot(content_item=item,metadata=VideoMetadata(platform="youtube",slot=slot,url=slot,views=1000,extraction_status="partial"))
    finally:current_principal.reset(handle)
    @contextmanager
    def database():
        with Session(engine) as session,session.begin():yield session
    monkeypatch.setattr(job_runtime,"database_session",database)
    barrier=Barrier(2)
    def complete(_):
        token=current_principal.set(principal)
        try:
            barrier.wait(timeout=10)
            job_runtime.complete_indexed_job(job_id,pid,IngestionJobStatus.PARTIAL_READY)
        finally:current_principal.reset(token)
    with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(complete,[1,2]))
    # A subsequent compatibility request is also an idempotent no-op.
    with Session(engine) as session,session.begin():complete_owned_analysis(session,principal,pid,False)
    with Session(engine) as session:
        entitlement=session.get(UserEntitlement,principal.user_id)
        assert entitlement.consumed==1 and entitlement.reserved==0
        assert session.get(AnalysisReservation,reservation_id).state=="completed"
        assert session.get(Project,pid).status=="partial_ready"
        assert len(session.scalars(select(UsageEvent).where(UsageEvent.reference_id==reservation_id,UsageEvent.kind=="analysis_completed")).all())==1
    _verify_late_failure_with_newer_reservation(engine, principal, pid, job_id, reservation_id, monkeypatch)


def _verify_late_failure_with_newer_reservation(engine, principal, pid, job_id, reservation_id, monkeypatch):
    from contextlib import contextmanager

    from app.core.access import current_principal
    from app.db.models.account import AnalysisReservation, UserEntitlement
    from app.db.models.ingestion_job import IngestionJob
    from app.db.models.project import Project
    from app.db.repositories.job_repository import JobRepository
    from app.services.account_usage import reserve
    from app.workers import job_runtime

    barrier = Barrier(2)
    with Session(engine) as session:
        terminal = JobRepository.to_record(session.get(IngestionJob, job_id))

    @contextmanager
    def database():
        with Session(engine) as session, session.begin():
            cached_project = session.get(Project, pid)
            assert cached_project.status == "partial_ready"
            barrier.wait(timeout=10)
            barrier.wait(timeout=10)
            yield session

    def fail_late():
        token = current_principal.set(principal)
        try:
            return _attempt_worker_failure(job_id, pid)
        finally:
            current_principal.reset(token)

    with monkeypatch.context() as patch:
        patch.setattr(job_runtime, "database_session", database)
        with ThreadPoolExecutor(max_workers=1) as pool:
            late_failure = pool.submit(fail_late)
            barrier.wait(timeout=10)
            with Session(engine) as session, session.begin():
                newer, _ = reserve(session, principal, pid, "newer-after-completion")
                newer.job_id = JobRepository(session).create(pid).id
                newer_id = newer.id
                session.get(Project, pid).status = "extracting"
            barrier.wait(timeout=10)
            assert late_failure.result(timeout=10) == "PARTIAL_READY"
    with Session(engine) as session:
        assert JobRepository.to_record(session.get(IngestionJob, job_id)) == terminal
        assert session.get(Project, pid).status == "extracting"
        assert session.get(AnalysisReservation, reservation_id).state == "completed"
        assert session.get(AnalysisReservation, newer_id).state == "reserved"
        entitlement = session.get(UserEntitlement, principal.user_id)
        assert (entitlement.consumed, entitlement.reserved) == (1, 1)


def _attempt_worker_failure(job_id, project_id):
    from types import SimpleNamespace

    from app.extraction.policy import ExtractionSafetyError
    from app.workers import job_runtime

    return job_runtime.retry_or_fail_job(
        SimpleNamespace(), job_id=job_id, project_id=project_id,
        exc=ExtractionSafetyError("Synthetic terminal failure."),
        error_code="INGESTION_FAILED", fallback_message="Extraction failed.",
    )


def _verify_conflicting_terminal_transitions(engine, monkeypatch):
    from contextlib import contextmanager
    from datetime import UTC, datetime, timedelta

    from app.core.access import current_principal
    from app.db.models.account import AnalysisReservation, DispatchOutbox, UserEntitlement, UsageEvent
    from app.db.models.ingestion_job import IngestionJob
    from app.db.models.project import Project
    from app.db.repositories.content_item_repository import ContentItemRepository
    from app.db.repositories.job_repository import JobRepository
    from app.db.repositories.metadata_repository import MetadataRepository
    from app.models.video import VideoMetadata
    from app.schemas.ingestion import IngestionJobStatus
    from app.services.account_usage import event, reserve
    from app.services.usage_reconciliation import mark_uncertain_operations
    from app.workers import job_runtime
    from tests.unit.test_account_entitlements import account, project

    for reconcile in (False, True):
        with Session(engine) as session, session.begin():
            principal = account(session)
            pid = project(session, principal)
            session.get(Project, pid).status = "indexing"
            reservation, _ = reserve(session, principal, pid, "terminal-race")
            job = JobRepository(session).create(pid)
            job_id, reservation_id = job.id, reservation.id
            job.status = "INDEXING"
            reservation.job_id, reservation.state = job_id, "processing"
            if reconcile:
                session.add(DispatchOutbox(id=job_id, reservation_id=reservation_id,
                                           task_name="creatorlens.ingest_project", argument=job_id, state="claimed"))
                event(session, principal.user_id, "ingestion_claimed", job_id)
            for slot in ("content_1", "content_2"):
                item = ContentItemRepository(session).upsert(
                    project_id=pid, slot=slot, platform="youtube", url=slot,
                    extraction_status="partial", transcript_available=False, transcript_segment_count=0,
                )
                MetadataRepository(session).create_snapshot(
                    content_item=item, metadata=VideoMetadata(
                        platform="youtube", slot=slot, url=slot, views=1000, extraction_status="partial",
                    ),
                )

        barrier = Barrier(2)

        @contextmanager
        def database():
            with Session(engine) as session, session.begin():
                # Keep these instances live so the lock queries must refresh preloaded rows.
                job = session.get(IngestionJob, job_id)
                reservation = session.get(AnalysisReservation, reservation_id)
                assert job.status == "INDEXING" and reservation.state == "processing"
                barrier.wait(timeout=10)
                yield session

        def compete(success):
            token = current_principal.set(principal)
            try:
                if success:
                    try:
                        job_runtime.complete_indexed_job(job_id, pid, IngestionJobStatus.PARTIAL_READY)
                        return True
                    except HTTPException as exc:
                        assert exc.status_code == 409
                        return False
                if reconcile:
                    with database() as session:
                        mark_uncertain_operations(session, now=datetime.now(UTC) + timedelta(hours=1))
                else:
                    try:
                        assert _attempt_worker_failure(job_id, pid) == "PARTIAL_READY"
                    except job_runtime.WorkerTaskFailedError as exc:
                        assert "analysis credit released" in str(exc)
            finally:
                current_principal.reset(token)

        with monkeypatch.context() as patch:
            patch.setattr(job_runtime, "database_session", database)
            with ThreadPoolExecutor(max_workers=2) as pool:
                completed, _ = pool.map(compete, (True, False))

        with Session(engine) as session:
            job = session.get(IngestionJob, job_id)
            entitlement = session.get(UserEntitlement, principal.user_id)
            reservation = session.get(AnalysisReservation, reservation_id)
            project_record = session.get(Project, pid)
            assert job.completed_at is not None
            if completed:
                assert (job.status, job.error_code) == ("PARTIAL_READY", None)
                assert (project_record.status, reservation.state) == ("partial_ready", "completed")
                assert (entitlement.consumed, entitlement.reserved) == (1, 0)
            elif reconcile:
                pytest.fail("Financial age scanning must not invalidate an indexing job.")
            else:
                assert (job.status, job.error_code) == ("FAILED", "EXTRACTION_UNAVAILABLE")
                assert (project_record.status, reservation.state) == ("failed", "failed")
                assert (entitlement.consumed, entitlement.reserved) == (0, 0)


def _verify_evaluation_publication_race(engine,monkeypatch):
    """Real PostgreSQL advisory locking prevents duplicate release publications."""
    from copy import deepcopy
    from app.evaluations import publication
    from app.evaluations.regression_runner import run_regression
    from app.db.models.evaluation import EvaluationRun,EvaluationResult
    report=run_regression('creatorlens_ci_smoke_v1',persist=False)
    identity=dict(source_fingerprint='f'*64,source_commit='e'*40,source_state='clean',source_commit_origin='offline_fixture')
    monkeypatch.setattr(publication,'source_identity',lambda *args:dict(identity))
    monkeypatch.setattr(publication,'execute_offline',lambda *args:deepcopy(report))
    barrier=Barrier(2)
    def publish(_):
        barrier.wait(timeout=10)
        with Session(engine) as session,session.begin():
            return publication.evaluate_and_publish(report.dataset,session=session).run_id
    with ThreadPoolExecutor(max_workers=2) as pool:ids=list(pool.map(publish,[1,2]))
    assert len(set(ids))==1
    with Session(engine) as session:
        runs=session.scalars(select(EvaluationRun)).all()
        assert len(runs)==1 and runs[0].passed_cases==5 and runs[0].status=='COMPLETED'
        assert len(session.scalars(select(EvaluationResult).where(EvaluationResult.run_id==ids[0])).all())==5


def _verify_index_publication_race(engine, project_id, monkeypatch):
    """Two writers can publish at most one generation from the same SQL snapshot."""
    from contextlib import contextmanager

    from app.db.repositories import storage_repository
    from app.models.rag import RagChunk

    @contextmanager
    def scoped_transaction():
        with Session(engine) as session, session.begin():
            yield session

    draft = RagChunk(
        chunk_id=str(uuid4()), project_id=project_id, platform="youtube",
        source_type="metadata", chunk_index=0, text="Fixture evidence",
        content_hash="fixture", citation_label="Metadata",
    )
    with monkeypatch.context() as patch:
        patch.setattr(storage_repository, "database_session", scoped_transaction)
        storage_repository.replace_rag_chunks(project_id, [draft])
        expected = storage_repository.get_rag_chunks(project_id)
        proposed = [draft.model_copy(update={"qdrant_point_id": str(uuid4())}) for _ in range(2)]
        barrier = Barrier(2)

        def attempt(candidate):
            barrier.wait(timeout=10)
            return storage_repository.publish_rag_index(project_id, [candidate], expected)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, proposed))
        assert sum(results) == 1
        assert storage_repository.get_rag_chunks(project_id) == [proposed[results.index(True)].model_dump()]

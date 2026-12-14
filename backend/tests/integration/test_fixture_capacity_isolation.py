"""Committed ordering controls for the provider-capacity PostgreSQL fixtures."""

from contextlib import contextmanager
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from app.db.models.account import AnalysisReservation
from app.db.models.ingestion_job import IngestionJob
from app.db.repositories import storage_repository
from app.extraction import accounting
from app.services import analysis_lifecycle, execution_authority as authority, provider_admission, usage_reconciliation
from tests.integration.execution_race_cases import (
    admit_extraction, extraction_capacity_rows, prepare_extraction_job, run,
    verify_cancellation_dispatch, verify_provider_admission_invalidation,
)
from tests.integration.maintenance_race_cases import admit_maintenance_metadata
from tests.unit.test_bounded_extraction import settings


def _prepare(database, config):
    with database() as session:
        principal, pending = prepare_extraction_job(session, config)
    with database() as session:
        job = session.get(IngestionJob, pending.job_id)
        reservation = session.get(AnalysisReservation, pending.reservation_id)
        claim = run(principal, None, lambda: authority.claim_phase(
            session, job, reservation, "extraction", config, pending.outbox_id,
        ))
    return principal, claim


@pytest.fixture
def capacity_ledger(db_session, monkeypatch):
    @contextmanager
    def database():
        with Session(db_session.get_bind()) as session, session.begin():
            yield session

    for module in (analysis_lifecycle, storage_repository, usage_reconciliation):
        monkeypatch.setattr(module, "database_session", database)
    monkeypatch.setattr(accounting, "configuration", lambda _: None)
    monkeypatch.setattr(provider_admission, "paid_configuration", lambda *_: Decimal(".01"))
    config = settings()
    assert config.extraction_max_concurrent_operations == 2
    principal, claim = _prepare(database, config)
    baseline = admit_extraction(database, config, principal, claim)
    return database, config, baseline


@pytest.mark.parametrize(("scenario", "first"), [
    ("invalidation", "admission"),
    ("invalidation", "invalidation"),
    ("cancellation", "dispatch"),
    ("cancellation", "cancellation"),
])
def test_committed_ordering_preserves_maintenance_capacity(capacity_ledger, scenario, first):
    database, config, baseline = capacity_ledger
    principal, claim = _prepare(database, config)
    if scenario == "invalidation":
        verify_provider_admission_invalidation(database, config, principal, claim, None,
                                               admission_first=first == "admission")
    else:
        verify_cancellation_dispatch(database, config, principal, claim, None, dispatch_first=first == "dispatch")

    maintenance_owner, maintenance_claim = _prepare(database, config)
    with database() as session:
        assert [row.id for row in extraction_capacity_rows(session)] == [baseline]
        identifier = run(maintenance_owner, maintenance_claim, lambda: admit_maintenance_metadata(
            session, maintenance_owner, maintenance_claim.project_id, config,
        ))
        assert {row.id: row.state for row in extraction_capacity_rows(session)} == {
            baseline: "admitted", identifier: "running",
        }


def test_maintenance_capacity_precondition_reports_fixture_contamination(capacity_ledger):
    database, config, baseline = capacity_ledger
    other, other_claim = _prepare(database, config)
    capacity_filler = admit_extraction(database, config, other, other_claim)
    principal, claim = _prepare(database, config)
    with pytest.raises(AssertionError, match="Shared fixture contamination") as blocked:
        with database() as session:
            run(principal, claim, lambda: admit_maintenance_metadata(session, principal, claim.project_id, config))
    diagnostic = str(blocked.value)
    assert all(value in diagnostic for value in ("2 counted", "limit=2", "extraction_metadata", "admitted",
                                                 baseline, capacity_filler, other_claim.job_id))
    with database() as session:
        assert {row.id: row.state for row in extraction_capacity_rows(session)} == {
            baseline: "admitted", capacity_filler: "admitted",
        }

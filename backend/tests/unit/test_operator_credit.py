"""Private financial controls against isolated real SQL and trusted adapter events."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import delete, event as sqlalchemy_event, select, update
from sqlalchemy.orm import Session

from app.core.access import current_principal
from app.core.config import Settings
from app.core.identity import JwksVerifier
from app.db import session as runtime
from app.db.models.account import AppUser, BudgetAccount, DispatchOutbox, ProviderOperation, RevokedSession, UsageEvent, UserEntitlement
from app.db.repositories.job_repository import JobRepository
from app.extraction import accounting
from app.services import account_usage, maintenance_coordination
from app.services import operator_access as access, operator_credit as credit, vector_maintenance as vectors
from app.services.provider_settlement import OUTCOME_EVENT
from tests.unit.test_account_entitlements import account
from tests.unit.test_bounded_extraction import admit, owned, unclaimed


@contextmanager
def private():
    token = current_principal.set(None)
    try:
        yield
    finally:
        current_principal.reset(token)


@pytest.fixture
def operator_env(db_session, monkeypatch):
    @contextmanager
    def session():
        with db_session.begin_nested():
            yield db_session

    for module in (access, credit, vectors, maintenance_coordination):
        monkeypatch.setattr(module, "database_session", session)
    principal = account(db_session)
    db_session.get(AppUser, principal.user_id).role = "admin"
    db_session.flush()
    return access.Operator(principal, int(datetime.now(UTC).timestamp()) + 900, b"synthetic-secret" * 3, "test-binding")


@pytest.fixture
def incident(db_session, owned, monkeypatch):
    principal, _, reservation, job, _ = owned
    monkeypatch.setattr("app.extraction.policy.observed_price", lambda *_: None)
    identifier = admit(db_session, owned)
    accounting.claim(db_session, identifier, principal)
    assert accounting.finish(db_session, identifier, "completed", response_status=200, verified_duration=30)
    JobRepository(db_session).fail(job.id, error_code="NEEDS_RECONCILIATION", error_message="Synthetic failure")
    job.lease_expires_at = None
    reservation.state = "needs_reconciliation"
    db_session.flush()
    return reservation, job, db_session.get(ProviderOperation, identifier)


def preview(operator, reservation):
    return credit.preview_credit(operator, reservation.id, reservation.user_id)


def apply(operator, reservation, token):
    return credit.apply_credit(operator, reservation.id, reservation.user_id, token,
                               action=credit.ACTION, confirmation=credit.ACTION, reason=credit.REASON)


def budgets(session):
    return dict(session.execute(select(BudgetAccount.id, BudgetAccount.reserved_usd)).all())


def test_incident_preview_is_read_only_and_apply_preserves_exposure(db_session, incident, operator_env):
    reservation, job, operation = incident
    ceilings = budgets(db_session)
    prior_operation = dict(operation.provider_details)
    events = db_session.scalars(select(UsageEvent.id)).all()
    with private():
        first = preview(operator_env, reservation)
        second = preview(operator_env, reservation)
        assert first["permitted"] and first["fingerprint"] == second["fingerprint"]
        assert first["state"]["entitlement"] == {"available": 4, "reserved": 1, "consumed": 0, "granted": 5}
        assert first["state"]["execution_active"] is False
        assert first["state"]["extraction_capacity_occupied"] == 0
        evidence, = first["state"]["providers"]
        assert (evidence["certainty"], evidence["response_status"], evidence["actual_billed_cost_usd"]) == (
            "confirmed_ended", 200, None,
        )
        assert reservation.state == "needs_reconciliation" and events == db_session.scalars(select(UsageEvent.id)).all()
        applied = apply(operator_env, reservation, first["preview"])
        duplicate = apply(operator_env, reservation, first["preview"])
        with pytest.raises(access.OperatorDenied, match="CONFLICTING_CREDIT_SETTLEMENT"):
            apply(operator_env, reservation, second["preview"])
    assert (applied["credit_delta"], applied["reserved"], applied["available"], applied["consumed"]) == (1, 0, 5, 0)
    assert applied["remaining_exposure"] == "actual_cost_unconfirmed"
    assert duplicate["credit_delta"] == 0 and duplicate["replayed"] and duplicate["audit_id"] == applied["audit_id"]
    assert job.status == "FAILED" and job.error_code == "NEEDS_RECONCILIATION"
    assert budgets(db_session) == ceilings
    assert operation.provider_details == prior_operation and operation.reserved_quantity == 1
    audit = db_session.get(UsageEvent, applied["audit_id"])
    assert audit.details["operator_id"] == operator_env.principal.user_id
    assert audit.details["provider_evidence"][0]["operation_id"] == operation.id


@pytest.mark.parametrize(("change", "reason"), [
    ("missing_event", "provider_evidence_insufficient"),
    ("uncertain", "provider_evidence_insufficient"),
    ("live", "execution_not_proven_closed"),
    ("publishable", "execution_not_proven_closed"),
    ("publication", "publication_or_completion_protected"),
    ("completion", "publication_or_completion_protected"),
])
def test_ineligible_ledger_cannot_produce_an_apply_ticket(db_session, incident, operator_env, change, reason):
    reservation, job, operation = incident
    if change == "missing_event":
        db_session.execute(delete(UsageEvent).where(UsageEvent.event_key == f"{OUTCOME_EVENT}:{operation.id}"))
    elif change == "uncertain":
        operation.state = "needs_reconciliation"
    elif change == "live":
        job.status = "EXTRACTING_METADATA"
    elif change == "publishable":
        db_session.get(DispatchOutbox, job.id).state = "pending"
    elif change == "publication":
        job.index_publication_digest = "a" * 64
    elif change == "completion":
        reservation.completion_mode = "deterministic"
    db_session.flush()
    with private():
        outcome = preview(operator_env, reservation)
        assert not outcome["permitted"] and outcome["reason"] == reason and "preview" not in outcome
        with pytest.raises(access.OperatorDenied, match="INVALID_PREVIEW"):
            apply(operator_env, reservation, "untrusted")
    assert reservation.state == "needs_reconciliation"


def test_authorization_freshness_and_exact_target(db_session, incident, operator_env, monkeypatch):
    reservation, _, _ = incident
    with pytest.raises(access.OperatorDenied, match="PRIVATE_CONTEXT_REQUIRED"):
        preview(operator_env, reservation)
    with private():
        with pytest.raises(access.OperatorDenied, match="RESERVATION_IDENTITY_UNVERIFIED"):
            credit.preview_credit(operator_env, reservation.id, str(uuid4()))
        first = preview(operator_env, reservation)
        with pytest.raises(access.OperatorDenied, match="CONFIRMATION_REQUIRED"):
            credit.apply_credit(operator_env, reservation.id, reservation.user_id, first["preview"],
                                action="cancel", confirmation=credit.ACTION, reason=credit.REASON)
        with pytest.raises(access.OperatorDenied, match="PREVIEW_SCOPE_MISMATCH"):
            credit.apply_credit(operator_env, reservation.id, str(uuid4()), first["preview"],
                                action=credit.ACTION, confirmation=credit.ACTION, reason=credit.REASON)
        with monkeypatch.context() as patch:
            now = datetime.now(UTC) + timedelta(minutes=6)
            patch.setattr(access, "database_now", lambda _: now)
            with pytest.raises(access.OperatorDenied, match="PREVIEW_EXPIRED"):
                apply(operator_env, reservation, first["preview"])
        entitlement = db_session.get(UserEntitlement, reservation.user_id)
        entitlement.consumed += 1
        db_session.flush()
        with pytest.raises(access.OperatorDenied, match="STALE_PREVIEW"):
            apply(operator_env, reservation, first["preview"])
        db_session.add(RevokedSession(id=operator_env.principal.session_id, user_id=operator_env.principal.user_id))
        db_session.flush()
        with pytest.raises(access.OperatorDenied, match="AUTHORIZATION_REQUIRED"):
            preview(operator_env, reservation)
    assert reservation.state == "needs_reconciliation"


def test_signed_google_identity_still_requires_database_admin(db_session, operator_env, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="offline", alg="ES256", use="sig")
    config = Settings(_env_file=None, ENVIRONMENT="test", OPERATOR_PREVIEW_KEY="offline-synthetic-token-key" * 2,
                      SUPABASE_URL="https://auth.example", SUPABASE_JWT_ISSUER="https://auth.example/auth/v1",
                      SUPABASE_JWKS_URL="https://auth.example/auth/v1/.well-known/jwks.json",
                      DATABASE_URL="postgresql+psycopg://synthetic@localhost/unused")
    monkeypatch.setattr(access, "get_settings", lambda: config)
    monkeypatch.setattr(access, "verifier", JwksVerifier(fetch=lambda _: {"keys": [jwk]}))
    ordinary = account(db_session)
    issued = int(datetime.now(UTC).timestamp())

    def bearer(principal):
        return jwt.encode({"sub": principal.user_id, "session_id": principal.session_id, "role": "authenticated",
                           "iss": config.supabase_jwt_issuer, "aud": config.supabase_jwt_audience,
                           "iat": issued, "exp": issued + 900, "amr": [{"method": "oauth"}],
                           "app_metadata": {"provider": "google", "providers": ["google"]},
                           "user_metadata": {"role": "admin"}},
                          key, algorithm="ES256", headers={"kid": "offline"})

    with private():
        with pytest.raises(access.OperatorDenied, match="AUTHORIZATION_REQUIRED"):
            access.Operator.authenticate(bearer(ordinary))
        with pytest.raises(Exception) as denied:
            access.Operator.authenticate("caller-supplied-identity")
        assert denied.value.status_code == 401
        assert access.Operator.authenticate(bearer(operator_env.principal)).principal.user_id == operator_env.principal.user_id


@pytest.mark.parametrize("boundary", ["entitlement", "reservation", "audit", "settlement_event", "commit"])
def test_financial_transaction_rolls_back_credit_and_audit(
    db_session, incident, operator_env, monkeypatch, boundary,
):
    reservation, _, _ = incident
    entitlement = db_session.get(UserEntitlement, reservation.user_id)
    ceilings = budgets(db_session)

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic reconciliation write failure")

    with private():
        ticket = preview(operator_env, reservation)["preview"]
        with monkeypatch.context() as patch:
            if boundary in {"entitlement", "reservation"}:
                model = UserEntitlement if boundary == "entitlement" else type(reservation)
                sqlalchemy_event.listen(model, "before_update", fail)
            elif boundary == "audit":
                patch.setattr(credit, "event", fail)
            elif boundary == "settlement_event":
                patch.setattr(account_usage, "event", fail)
            else:
                def factory():
                    session = Session(bind=db_session.connection(), join_transaction_mode="create_savepoint")
                    sqlalchemy_event.listen(session, "before_commit", fail)
                    return session

                patch.setattr(runtime, "get_session_factory", lambda: factory)
                patch.setattr(credit, "database_session", runtime.database_session)
            try:
                with pytest.raises(RuntimeError, match="synthetic reconciliation write failure"):
                    apply(operator_env, reservation, ticket)
            finally:
                if boundary in {"entitlement", "reservation"}:
                    sqlalchemy_event.remove(model, "before_update", fail)
        db_session.expire_all()
        assert entitlement.reserved == 1 and entitlement.consumed == 0 and reservation.state == "needs_reconciliation"
        assert budgets(db_session) == ceilings and credit._audit(db_session, reservation.id) is None
        assert db_session.scalar(select(UsageEvent.id).where(
            UsageEvent.event_key == f"analysis_failed:{reservation.id}",
        )) is None
        assert apply(operator_env, reservation, ticket)["credit_delta"] == 1

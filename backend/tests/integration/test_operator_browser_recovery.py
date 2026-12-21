"""Exercise the private browser command with local HTTP and synthetic identity."""

import base64
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.client import HTTPConnection
import json
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import ec
import httpx
import jwt
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app import operator_cli
from app.core.config import Settings
from app.core.identity import JwksVerifier
from app.db.models.account import AppUser, RevokedSession, UsageEvent
from app.services import legacy_reconciliation as legacy
from app.services import operator_access as access
from app.services import operator_browser as browser
from app.services import operator_credit as credit
from app.services.account_usage import balance
from tests.integration.test_legacy_reconciliation import admission, budget_totals, environment, legacy_fixture
from tests.unit.test_account_entitlements import account
from tests.unit.test_operator_credit import operator_env


AUTH = "https://auth.example/auth/v1"
PUBLISHABLE_KEY = "sb_publishable_synthetic"


@pytest.fixture
def auth_settings():
    return Settings(
        _env_file=None, ENVIRONMENT="test", SUPABASE_URL="https://auth.example",
        SUPABASE_JWT_ISSUER=AUTH, SUPABASE_JWKS_URL=f"{AUTH}/.well-known/jwks.json",
        DATABASE_URL="postgresql+psycopg://synthetic@localhost/unused",
    )


@pytest.fixture
def callback():
    with browser._LoopbackServer(f"{AUTH}/authorize", port=0) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()

        def get(path, **headers):
            connection = HTTPConnection(browser.LOOPBACK_HOST, server.server_port, timeout=2)
            try:
                connection.request("GET", path, headers=headers)
                response = connection.getresponse()
                return response.status, response.headers, response.read()
            finally:
                connection.close()

        try:
            yield server, get
        finally:
            server.shutdown()
            thread.join()


def test_callback_binds_to_browser_and_accepts_one_valid_code(callback, capsys):
    server, get = callback
    path = browser.CALLBACK_PATH
    code = "synthetic-code"
    assert server.server_address[0] == "127.0.0.1"
    assert get(server.start_path, Host="untrusted.example")[0] == 400
    assert get(f"{path}?code={code}")[0] == 404
    status, headers, _ = get(server.start_path)
    assert status == 302 and headers["Location"] == f"{AUTH}/authorize"
    cookie = headers["Set-Cookie"]
    assert all(attribute in cookie for attribute in ("HttpOnly", "SameSite=Lax", f"Path={path}"))
    assert headers["Referrer-Policy"] == "no-referrer" and headers["Cache-Control"] == "no-store"
    client_cookie = cookie.split(";", 1)[0]

    assert get(f"{path}?code={code}")[0] == 400
    assert get(f"{path}?code={code}", Cookie=f"{browser.COOKIE}=forged")[0] == 400
    assert get(f"{path}/other?code={code}", Cookie=client_cookie)[0] == 404
    assert get(f"{path}?code={code}&code=duplicate", Cookie=client_cookie)[0] == 400
    assert server.code is None and not server.finished

    status, headers, body = get(f"{path}?code={code}", Cookie=client_cookie)
    assert status == 200 and "Max-Age=0" in headers["Set-Cookie"]
    assert server.code == code and server.finished
    assert code.encode() not in body
    assert get(f"{path}?code=replayed", Cookie=client_cookie)[0] == 400
    assert server.code == code
    assert code not in capsys.readouterr().err


def test_expired_callback_cannot_complete(callback, monkeypatch):
    server, get = callback
    _, headers, _ = get(server.start_path)
    original_accept = server.get_request

    def accept_complete_request():
        connection, address = original_accept()
        # Isolate the callback's expiry decision from the independent socket
        # deadline, which can close an expired connection before HTTP parsing.
        connection.settimeout(2)
        return connection, address

    monkeypatch.setattr(server, "get_request", accept_complete_request)
    server.deadline = 0
    cookie = headers["Set-Cookie"].split(";", 1)[0]
    assert get(f"{browser.CALLBACK_PATH}?code=expired", Cookie=cookie)[0] == 400
    assert server.code is None and not server.finished


@pytest.mark.parametrize("status", [200, 302, 400])
def test_native_pkce_exchange_is_bound_to_trusted_endpoint(auth_settings, monkeypatch, status):
    requests = []

    def callback_code(authorize_url):
        url = urlsplit(authorize_url)
        assert url._replace(query="").geturl() == f"{AUTH}/authorize"
        authorization.update(parse_qs(url.query))
        return "synthetic-code"

    def respond(request):
        requests.append(request)
        assert request.method == "POST"
        assert str(request.url) == f"{AUTH}/token?grant_type=pkce"
        assert request.headers["apikey"] == PUBLISHABLE_KEY
        body = json.loads(request.content)
        assert body["auth_code"] == "synthetic-code"
        digest = sha256(body["code_verifier"].encode()).digest()
        assert authorization["code_challenge"] == [base64.urlsafe_b64encode(digest).decode().rstrip("=")]
        return httpx.Response(status, headers={"Location": "https://untrusted.example"}, json={
            "access_token": "synthetic-access", "refresh_token": "synthetic-unused-refresh",
        })

    authorization = {}
    client_factory = httpx.Client
    monkeypatch.setattr(browser, "_await_code", callback_code)
    monkeypatch.setattr(browser.httpx, "Client",
                        lambda **options: client_factory(transport=httpx.MockTransport(respond), **options))
    if status == 200:
        assert browser.sign_in(auth_settings, PUBLISHABLE_KEY) == "synthetic-access"
    else:
        with pytest.raises(access.OperatorDenied, match="^OPERATOR_CODE_EXCHANGE_FAILED$"):
            browser.sign_in(auth_settings, PUBLISHABLE_KEY)
    assert len(requests) == 1
    assert authorization["provider"] == ["google"]
    assert authorization["redirect_to"] == ["http://127.0.0.1:8765/operator/callback"]
    assert authorization["code_challenge_method"] == ["s256"]


@pytest.mark.parametrize("secret", ["", "sb_secret_synthetic", jwt.encode({"role": "service_role"}, "a" * 32)])
def test_missing_or_privileged_project_key_is_rejected_before_browser(auth_settings, monkeypatch, secret):
    monkeypatch.setattr(browser, "_await_code", lambda *_: pytest.fail("Browser must stay closed"))
    with pytest.raises(access.OperatorDenied, match="^OPERATOR_PUBLISHABLE_KEY_REQUIRED$"):
        browser.sign_in(auth_settings, secret)


@pytest.fixture
def recovery(db_session, environment, operator_env, auth_settings, monkeypatch, capsys):
    owner, _, reservation, _, operations = legacy_fixture(db_session)
    db_session.get(AppUser, owner.user_id).role = "admin"
    db_session.flush()
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = jwt.algorithms.ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
    jwk["kid"] = "synthetic"
    monkeypatch.setattr(access, "verifier", JwksVerifier(fetch=lambda url: {"keys": [jwk]}))
    monkeypatch.setattr(access, "get_settings", lambda: auth_settings)
    monkeypatch.setattr(operator_cli, "get_settings", lambda: auth_settings)
    monkeypatch.setattr(operator_cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(operator_cli.getpass, "getpass", lambda *_: pytest.fail("No JWT prompt"))
    monkeypatch.setenv("NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY", PUBLISHABLE_KEY)

    def run(answers, *, actor=owner, claims=None, key_id="synthetic", signing_algorithm="ES256", signer=None):
        now = int(datetime.now(UTC).timestamp())
        payload = {
            "iss": AUTH, "aud": "authenticated", "sub": actor.user_id, "session_id": actor.session_id,
            "iat": now, "exp": now + 900, "role": "authenticated", "amr": [{"method": "oauth"}],
            "app_metadata": {"provider": "google", "providers": ["google"]},
            **(claims or {}),
        }
        payload = {name: value for name, value in payload.items() if value is not None}
        token = jwt.encode(payload, signer or key, algorithm=signing_algorithm, headers={"kid": key_id})
        monkeypatch.setattr(browser, "sign_in", lambda *_: token)
        replies = iter(answers)

        def reply(prompt):
            response = next(replies)
            return response(prompt) if callable(response) else response

        monkeypatch.setattr("builtins.input", reply)
        result = operator_cli.main(["legacy-recover", "--owner", owner.user_id, "--reservation", reservation.id])
        assert next(replies, None) is None
        output = capsys.readouterr()
        assert token not in output.out + output.err and '"preview":' not in output.out
        return result, output

    return owner, reservation, operations, run


def audit_rows(session):
    return session.scalars(select(UsageEvent).where(UsageEvent.kind.in_((legacy.AUDIT, credit.AUDIT_KIND)))).all()


@pytest.mark.parametrize("reason", ["non-admin", "revoked", "other-owner"])
def test_browser_command_rejects_ineligible_identity(db_session, recovery, reason):
    owner, _, _, run = recovery
    actor = owner
    expected = "OPERATOR_AUTHORIZATION_REQUIRED"
    if reason == "non-admin":
        db_session.get(AppUser, owner.user_id).role = "user"
    elif reason == "revoked":
        db_session.add(RevokedSession(id=owner.session_id, user_id=owner.user_id))
    else:
        actor = account(db_session)
        db_session.get(AppUser, actor.user_id).role = "admin"
        expected = "OPERATOR_OWNER_MISMATCH"
    db_session.flush()
    result, output = run([], actor=actor)
    assert result == 2 and json.loads(output.err) == {"error": expected}
    assert not audit_rows(db_session)


@pytest.mark.parametrize(("claims", "stage", "reason", "status"), [
    ({"iss": "https://untrusted.example/auth/v1"}, "jwt_claims", "issuer_mismatch", 401),
    ({"aud": "synthetic-unexpected-audience"}, "jwt_claims", "audience_mismatch", 401),
    ({"exp": 1}, "jwt_claims", "token_expired", 401),
    ({"iat": 9999999999}, "jwt_claims", "token_not_yet_valid", 401),
    ({"iss": None}, "jwt_claims", "required_claim_missing", 401),
    ({"sub": "invalid"}, "jwt_claims", "claims_invalid", 401),
    ({"role": "service_role"}, "jwt_claims", "authenticated_session_required", 401),
    ({"is_anonymous": True}, "jwt_claims", "authenticated_session_required", 401),
    ({"app_metadata": {"provider": "email"}}, "google_identity", "google_provider_required", 403),
    ({"app_metadata": {"provider": "google", "providers": ["google", "email"]}},
     "google_identity", "exclusive_google_provider_required", 403),
    ({"amr": [{"method": "password"}]}, "google_identity", "oauth_method_required", 403),
])
def test_private_cli_identifies_claim_rejection_before_database(recovery, monkeypatch, caplog, claims, stage, reason, status):
    _, _, _, run = recovery
    monkeypatch.setattr(access, "database_session", lambda: pytest.fail("Identity is unverified"))
    result, output = run([], claims=claims)
    facts = {"stage": stage, "reason": reason, "http_status": status}
    assert result == 2 and json.loads(output.err) == {"error": "OPERATOR_AUTHENTICATION_REJECTED", **facts}
    record, = [row for row in caplog.records if row.message == "operator.operator_authentication_rejected"]
    assert record.diagnostic_fields == facts
    assert "https://untrusted.example" not in output.err + caplog.text
    assert "synthetic-unexpected-audience" not in output.err + caplog.text


@pytest.mark.parametrize(("problem", "stage", "reason", "status"), [
    ("algorithm", "jwt_header", "signing_algorithm_unsupported", 401),
    ("key", "jwks_key_selection", "trusted_signing_key_missing", 401),
    ("signature", "jwt_signature", "signature_invalid", 401),
    ("outage", "jwks_refresh", "verification_keys_unavailable", 503),
])
def test_private_cli_distinguishes_key_and_signature_failures(recovery, monkeypatch, caplog, problem, stage, reason, status):
    _, _, _, run = recovery
    secret_marker = "sensitive-synthetic-diagnostic"
    options = {}
    if problem == "algorithm":
        options.update(signing_algorithm="HS256", signer="synthetic-hmac-test-signing-value")
    elif problem == "key":
        options["key_id"] = secret_marker
    elif problem == "signature":
        options["signer"] = ec.generate_private_key(ec.SECP256R1())
    else:
        def unavailable(_):
            raise TimeoutError(secret_marker)

        monkeypatch.setattr(access.verifier, "fetch", unavailable)
    monkeypatch.setattr(access, "database_session", lambda: pytest.fail("Identity is unverified"))
    result, output = run([], **options)
    assert result == 2
    assert json.loads(output.err) == {
        "error": "OPERATOR_AUTHENTICATION_REJECTED", "stage": stage, "reason": reason, "http_status": status,
    }
    assert secret_marker not in output.err + caplog.text


def test_invalid_local_settings_stop_before_browser(monkeypatch, capsys):
    def invalid_settings():
        raise ValueError("sensitive-synthetic-diagnostic")

    monkeypatch.setattr(operator_cli, "get_settings", invalid_settings)
    monkeypatch.setattr(operator_cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(browser, "sign_in", lambda *_: pytest.fail("Browser must stay closed"))
    result = operator_cli.main(["legacy-recover", "--owner", str(uuid4()), "--reservation", str(uuid4())])
    assert result == 2
    assert json.loads(capsys.readouterr().err) == {"error": "OPERATOR_LOCAL_CONFIGURATION_INVALID"}


def test_unclassified_authentication_error_keeps_safe_legacy_contract(recovery, monkeypatch):
    _, _, _, run = recovery

    def reject(*args):
        raise HTTPException(401, "sensitive-synthetic-diagnostic")

    monkeypatch.setattr(access.verifier, "verify", reject)
    monkeypatch.setattr(access, "database_session", lambda: pytest.fail("Identity is unverified"))
    result, output = run([])
    assert result == 2
    assert json.loads(output.err) == {
        "error": "OPERATOR_AUTHENTICATION_REJECTED", "stage": "authentication",
        "reason": "authentication_rejected", "http_status": 401,
    }


def test_expired_preview_cannot_write_an_audit(db_session, recovery, monkeypatch):
    _, _, _, run = recovery

    def confirm_after_expiry(prompt):
        assert legacy.ACTION in prompt
        now = datetime.now(UTC) + timedelta(seconds=access.PREVIEW_SECONDS + 1)
        monkeypatch.setattr(access, "database_now", lambda _: now)
        return legacy.ACTION

    result, output = run([confirm_after_expiry])
    assert result == 2 and "PREVIEW_EXPIRED" in output.err
    assert not audit_rows(db_session)


def test_review_confirmation_audits_and_credit_are_independent(db_session, recovery, capsys):
    owner, reservation, operations, run = recovery
    original_money = budget_totals(db_session)
    original_provider_data = [dict(row.provider_details) for row in operations]

    def decline_closure(prompt):
        assert legacy.ACTION in prompt
        printed = capsys.readouterr().out
        assert '"eligible": true' in printed and '"historical_events_verified": true' in printed
        assert all(row.id in printed for row in operations)
        assert '"preview":' not in printed
        return "yes"

    assert run([decline_closure])[0] == 0
    assert not audit_rows(db_session)
    assert balance(db_session, owner.user_id)["reserved"] == 1

    result, output = run([legacy.ACTION, "review_credit", ""])
    assert result == 0 and '"permitted": true' in output.out and '"credit_delta": 0' in output.out
    closure, = audit_rows(db_session)
    assert closure.kind == legacy.AUDIT and closure.details["operator_id"] == owner.user_id
    assert {row["operation_id"] for row in closure.details["evidence"]["operations"]} == {row.id for row in operations}
    assert reservation.state == "needs_reconciliation"
    assert balance(db_session, owner.user_id)["reserved"] == 1

    result, output = run(["review_credit", credit.ACTION])
    assert result == 0 and '"already_resolved": true' in output.out and '"credit_delta": 1' in output.out
    result, output = run(["review_credit"])
    assert result == 0 and '"reason": "already_applied"' in output.out
    audits = {row.kind: row for row in audit_rows(db_session)}
    assert set(audits) == {legacy.AUDIT, credit.AUDIT_KIND}
    assert len(audit_rows(db_session)) == 2
    assert audits[credit.AUDIT_KIND].details["operator_id"] == owner.user_id
    assert balance(db_session, owner.user_id)["reserved"] == 0
    assert reservation.state == "failed"
    assert budget_totals(db_session) == original_money
    assert [row.provider_details for row in operations] == original_provider_data

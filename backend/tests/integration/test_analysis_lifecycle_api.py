"""Exercise lifecycle routes through actual middleware and disposable SQL."""
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.api import account as account_api
from app.core import authenticated_access as access, authentication_middleware, config
from app.core.failures import OperationalHTTPError
from app.services import ingestion_service, project_service
from app.db.repositories import storage_repository
from tests.unit.test_account_entitlements import account
from tests.unit.test_analysis_lifecycle import transactions
from tests.unit.test_bounded_extraction import unclaimed


def test_lifecycle_http_scope_status_and_cors(db_session, unclaimed, transactions, monkeypatch):
    from app.main import app, settings

    owner, project_id, reservation, job, _ = unclaimed
    visitor = account(db_session)
    for module in (access, account_api, ingestion_service, project_service, storage_repository):
        monkeypatch.setattr(module, "database_session", transactions)
    monkeypatch.setattr(config, "validate_verification_configuration", lambda _: None)
    monkeypatch.setattr(authentication_middleware, "get_settings", lambda: settings)
    monkeypatch.setattr(access, "verifier", SimpleNamespace(
        verify=lambda token, _: {"fixture-owner": owner, "fixture-visitor": visitor}[token],
    ))
    monkeypatch.setattr(access, "enforce_rate", lambda *_: None)
    monkeypatch.setattr(project_service, "get_project_detail_record", storage_repository.get_project_detail_record)
    monkeypatch.setattr("app.services.maintenance.maintain_owner",
                        lambda: (_ for _ in ()).throw(AssertionError("Unexpected passive maintenance")))

    client = TestClient(app)
    path = f"/api/projects/{project_id}"
    cancel = f"{path}/jobs/{job.id}/cancel"
    archive = f"{path}/analyses/{reservation.id}/archive"
    restore = f"{path}/analyses/{reservation.id}/restore"
    headers = {"Authorization": "Bearer fixture-owner"}
    foreign = {"Authorization": "Bearer fixture-visitor"}
    for route in (cancel, archive, restore):
        assert client.post(route).status_code == 401
        response = client.post(route, headers=foreign)
        assert response.status_code == 404 and "fixture-" not in response.text
    ineligible = client.post(archive, headers=headers)
    assert ineligible.status_code == 409
    assert ineligible.json()["code"] == "ANALYSIS_ARCHIVE_INELIGIBLE"
    assert ineligible.json()["reference"]
    response = client.post(cancel, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["cancellation_applied"] and response.json()["job_id"] == job.id
    status = client.get(path + "/status", params={"job_id": job.id}, headers=headers)
    assert status.json()["terminal_reason"] == "cancelled" and status.json()["progress_percent"] == 100
    assert client.post(archive, headers=headers).json()["archive_eligible"] is False
    assert client.get("/api/projects", headers=headers).json()["projects"] == []
    archived = client.get("/api/projects", params={"visibility": "archived"}, headers=headers).json()["projects"]
    assert archived[0]["analysis"]["reservation_id"] == reservation.id
    assert client.get(path, headers=headers).status_code == 200
    assert client.post(restore, headers=headers).json()["visibility_changed"] is True
    assert client.get("/api/account", headers=headers).json()["usage"]["available"] == 5

    def rate_limited(*_):
        raise OperationalHTTPError(429, "Request limit reached.", code="RATE_LIMITED", subsystem="redis",
                                   stage="rate_admission", headers={"Retry-After": "42"})

    monkeypatch.setattr(access, "enforce_rate", rate_limited)
    origin = settings.cors_origin_list[0]
    allowed = client.post(cancel, headers={**headers, "Origin": origin})
    assert allowed.status_code == 429 and allowed.headers["Retry-After"] == "42"
    assert allowed.headers["Access-Control-Allow-Origin"] == origin
    assert "retry-after" in allowed.headers["Access-Control-Expose-Headers"].lower()
    denied = client.post(cancel, headers={**headers, "Origin": "https://untrusted.invalid"})
    assert "Access-Control-Allow-Origin" not in denied.headers

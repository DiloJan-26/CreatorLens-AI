"""Offline failure contracts and cleanup boundaries."""
import asyncio
import json
import logging
from types import SimpleNamespace

import anyio
import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel

from app.core.config import Settings
from app.core.failures import Failure
from app.core.http_errors import RequestDiagnostics, http_error, validation_error
from app.core.identity import JwksVerifier
from app.core.logging import SafeEventFormatter, diagnostic_reference, report_failure
from app.db import session as storage


@pytest.mark.parametrize("role", ["web", "worker"])
def test_rendered_exception_omits_raw_chain(role):
    private = "synthetic-private-request-body"
    secret = "synthetic-secret-credential"
    formatter = SafeEventFormatter(role, (secret,))
    record = logging.LogRecord("test", 40, __file__, 1, "bad %s", [private], None)
    try:
        try:
            raise ValueError(private)
        except ValueError as exc:
            raise RuntimeError(secret) from exc
    except RuntimeError as exc:
        record.exc_info = (type(exc), exc, exc.__traceback__)
    rendered = formatter.format(record)
    assert secret not in rendered and private not in rendered
    assert [item["exception_type"] for item in json.loads(rendered)["exceptions"]] == [
        "RuntimeError", "ValueError"]


def test_async_request_context_isolated_and_propagates_to_anyio_threads():
    async def app(scope, _receive, _send):
        reference = diagnostic_reference()
        await asyncio.sleep(0)
        assert reference == await anyio.to_thread.run_sync(diagnostic_reference)
        return reference

    async def main():
        middleware = RequestDiagnostics(app)
        first, second = await asyncio.gather(
            middleware({"type": "http"}, None, None),
            middleware({"type": "http"}, None, None),
        )
        assert first and second and first != second and diagnostic_reference() is None

    asyncio.run(main())


@pytest.mark.parametrize("fetch", [
    lambda _: {"keys": None},
    lambda _: {"keys": []},
])
def test_jwks_dependency_status_is_distinguished_from_unknown_signing_key(fetch):
    key = "eyJhbGciOiJFUzI1NiIsImtpZCI6ImZpeHR1cmUifQ.e30.YQ"
    verifier = JwksVerifier(fetch=fetch)
    config = Settings(_env_file=None)
    expected = 503 if fetch(None)["keys"] is None else 401
    with pytest.raises(HTTPException) as exc:
        verifier.verify(key, config)
    assert exc.value.status_code == expected


def test_invalid_credentials_do_not_fetch_jwks_and_transport_outage_fails_closed():
    def outage(_):
        raise httpx.ConnectTimeout("synthetic-secret")
    verifier = JwksVerifier(fetch=outage)
    config = Settings(_env_file=None)
    with pytest.raises(HTTPException) as invalid:
        verifier.verify("bad-token", config)
    assert invalid.value.status_code == 401
    key = "eyJhbGciOiJFUzI1NiIsImtpZCI6ImZpeHR1cmUifQ.e30.YQ"
    with pytest.raises(HTTPException) as unavailable:
        verifier.verify(key, config)
    assert unavailable.value.status_code == 503
    assert unavailable.value.failure.code == "AUTH_VERIFICATION_UNAVAILABLE"


def test_validation_fields_are_safe_and_preserve_http_headers():
    protected = "synthetic-credential"

    class Payload(BaseModel):
        message: int
        measurements: dict[str, int]

    app = FastAPI()
    app.add_exception_handler(RequestValidationError, validation_error)

    @app.post("/test")
    def accept(data: Payload):
        return data

    result = TestClient(app).post("/test", json={"message": protected, "measurements": {protected: protected}})
    assert protected not in result.text
    assert [error["loc"] for error in result.json()["detail"]] == [
        ["body", "message"], ["body", "measurements", "field"]]
    assert result.status_code == 422
    auth = http_error(HTTPException(401, "Sign in.", headers={"WWW-Authenticate": "Bearer"}))
    assert auth.headers["WWW-Authenticate"] == "Bearer"
    limit = http_error(HTTPException(429, "Try later.", headers={"Retry-After": "42"}))
    assert limit.headers["Retry-After"] == "42"
    assert json.loads(limit.body)["code"] == "RATE_LIMITED"


def test_rollback_and_close_failures_preserve_primary_exception(monkeypatch, caplog):
    def broken():
        raise RuntimeError("secondary")
    damaged = SimpleNamespace(rollback=broken, close=broken)
    monkeypatch.setattr(storage, "get_session_factory", lambda: lambda: damaged)
    original = ValueError("primary")
    with pytest.raises(ValueError) as result, storage.database_session():
        raise original
    assert result.value is original
    assert [record.msg for record in caplog.records] == [
        "database.transaction_aborted", "database.rollback_failed", "database.close_failed"]


def test_failure_logging_cannot_mask_primary_exception():
    def broken(*args, **kwargs):
        raise RuntimeError("logger unavailable")
    report_failure(SimpleNamespace(log=broken), "event", Failure("INTERNAL_ERROR", "api", "request", "Failed."))



def test_unexpected_http_failure_is_safe_and_retains_cors(caplog):
    app = FastAPI()
    app.add_middleware(RequestDiagnostics)
    app.add_middleware(CORSMiddleware, allow_origins=["https://fixture.invalid"])

    @app.get("/test")
    def failure():
        raise RuntimeError("synthetic-private-request-body")

    with TestClient(app) as client:
        response = client.get("/test", headers={"Origin": "https://fixture.invalid"})
    assert response.status_code == 500
    assert response.headers["Access-Control-Allow-Origin"] == "https://fixture.invalid"
    body = response.json()
    assert body["code"] == "INTERNAL_ERROR" and len(body["reference"]) == 32
    assert "synthetic-private-request-body" not in response.text + caplog.text



def test_worker_failure_recording_error_does_not_replace_primary(monkeypatch, caplog):
    from contextlib import contextmanager
    from app.workers import job_runtime

    @contextmanager
    def unavailable():
        raise RuntimeError("synthetic DB cleanup secret")
        yield

    monkeypatch.setattr(job_runtime, "database_session", unavailable)
    error = HTTPException(429, "synthetic primary detail")
    with pytest.raises(job_runtime.WorkerTaskFailedError, match="Request limit reached"):
        job_runtime.retry_or_fail_job(SimpleNamespace(), job_id="fixture-job", project_id="fixture-project",
                                      exc=error, error_code="INGESTION_FAILED", fallback_message="Ingestion failed.")
    assert [entry.failure.code for entry in caplog.records] == [
        "RATE_LIMITED", "FAILURE_RECORDING_FAILED"]
    assert "synthetic DB cleanup secret" not in caplog.text


def test_consecutive_worker_diagnostic_scopes_do_not_leak():
    from app.core.logging import diagnostic_scope

    with diagnostic_scope(request_id="first-worker"):
        assert diagnostic_reference() == "first-worker"
    with diagnostic_scope(job_id="second"):
        assert diagnostic_reference() is None
    assert diagnostic_reference() is None



def test_embedding_init_failure_retains_safe_stage_without_loading_model(monkeypatch):
    from app.services import embedding_service

    def unavailable(**kwargs):
        raise OSError("synthetic private artifact path")

    monkeypatch.setattr(embedding_service, "_runtime", None)
    monkeypatch.setattr(embedding_service, "TextEmbedding", unavailable)
    with pytest.raises(OSError) as error:
        embedding_service.get_embedding_token_budget()
    assert error.value.failure.code == "EMBEDDING_INITIALIZATION_FAILED"
    assert error.value.failure.stage == "model_assets"


def test_lazy_embedding_failure_is_attributed_to_inference():
    from app.services import embedding_service

    class Unavailable:
        def embed(self, prepared, *, batch_size):
            yield []
            raise RuntimeError("synthetic model error")

    vectors = embedding_service._inference_vectors(Unavailable(), ["fixture"])
    assert next(vectors) == []
    with pytest.raises(RuntimeError) as error:
        next(vectors)
    assert error.value.failure.code == "EMBEDDING_INFERENCE_FAILED"
    assert error.value.failure.stage == "inference"

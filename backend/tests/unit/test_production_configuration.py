"""Production invariants and minimal profiles, using no external services."""
from decimal import Decimal
from uuid import uuid4
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from app.core.config import Settings
from app.core.access import current_principal
from app.core.identity import Principal
from app.services.provider_admission import paid_configuration,operation_scope


def test_approved_product_defaults_need_no_environment_overrides():
    s=Settings(_env_file=None)
    assert (s.initial_free_analyses,s.concurrent_analyses_per_user,s.assistant_admissions_per_analysis,s.semantic_attempts_per_slot)==(5,1,20,2)
    assert s.assistant_prompt_limit == 20
    assert (s.assistant_thinking_level, s.assistant_max_output_tokens) == ("medium", 4096)
    assert (s.authenticated_requests_per_minute,s.analysis_requests_per_minute,s.paid_requests_per_minute)==(120,2,12)
    assert (s.extraction_max_video_seconds,s.extraction_max_url_bytes,s.extraction_max_response_bytes,s.extraction_timeout_seconds,s.extraction_max_concurrent_operations)==(300,2048,2097152,30,1)
    assert (s.provider_operation_ceiling_usd,s.user_budget_usd,s.global_budget_usd)==(Decimal(".05"),Decimal(".50"),Decimal("2"))
    assert s.supadata_credit_pool_cap==100 and s.supadata_credit_limit==0 and s.provider_emergency_stop


def test_assistant_reasoning_configuration_and_admission_ceiling(monkeypatch):
    from app.core.model_policy import model_configuration_error

    monkeypatch.setenv("ASSISTANT_THINKING_LEVEL", "low")
    settings = Settings(_env_file=None, PROVIDER_EMERGENCY_STOP=False, GEMINI_API_KEY="offline-only")
    assert settings.assistant_thinking_level == "low"
    assert paid_configuration(settings, "assistant") == Decimal("0.05")
    too_low = settings.model_copy(update={"provider_operation_ceiling_usd": Decimal("0.03051")})
    with pytest.raises(HTTPException, match="Operation ceiling"):
        paid_configuration(too_low, "assistant")
    assert model_configuration_error(settings) is None
    monkeypatch.setenv("ASSISTANT_THINKING_LEVEL", "minimal")
    assert model_configuration_error(Settings(_env_file=None, LLM_MODEL="gemini-3.8-flash"))
    monkeypatch.setenv("ASSISTANT_THINKING_LEVEL", "unsupported")
    with pytest.raises(ValidationError, match="ASSISTANT_THINKING_LEVEL"):
        Settings(_env_file=None)


@pytest.mark.parametrize("value", ["0", "-1", "2.5", "invalid", ""])
def test_prompt_allowance_rejects_invalid_environment_values(monkeypatch, value):
    monkeypatch.setenv("ASSISTANT_PROMPT_LIMIT", value)
    with pytest.raises(ValidationError, match="ASSISTANT_PROMPT_LIMIT"):
        Settings(_env_file=None)


@pytest.mark.parametrize("obsolete",[{"PAID_OPERATIONS_ENABLED":True},{"EXTRACTION_ENABLED":True},{"APPLICATION_ACCESS_MODE":"disabled","DEMO_ACCESS_MODE":"local","DEMO_ALLOW_PROVIDER_CALLS":True}])
def test_retired_switches_cannot_release_emergency_stop(obsolete):
    s=Settings(_env_file=None,**obsolete)
    assert s.provider_emergency_stop
    with pytest.raises(HTTPException):paid_configuration(s,"assistant")


@pytest.mark.parametrize("user,operation",[(False,True),(True,False),(False,False)])
def test_releasing_stop_does_not_skip_identity_or_admission(monkeypatch,user,operation):
    from app.services import llm_service
    settings=Settings(_env_file=None,PROVIDER_EMERGENCY_STOP=False,GEMINI_API_KEY="offline-only")
    monkeypatch.setattr(llm_service,"get_settings",lambda:settings)
    monkeypatch.setattr(llm_service,"_get_gemini_llm",lambda **kwargs:pytest.fail("Unadmitted SDK construction"))
    token=current_principal.set(Principal(str(uuid4()),str(uuid4()),1) if user else None)
    try:
        with operation_scope("synthetic" if operation else None),pytest.raises(llm_service.LLMConfigurationError):llm_service.get_llm()
    finally:current_principal.reset(token)


@pytest.mark.parametrize("platform",["instagram","facebook"])
def test_supported_platforms_still_require_safe_urls_before_provider_request(monkeypatch,platform):
    from app.extraction import bounded_provider
    from app.extraction.policy import ExtractionSafetyError
    monkeypatch.setattr(bounded_provider,"request",lambda *args:pytest.fail("Unsupported provider request"))
    from tests.unit.test_bounded_extraction import settings
    monkeypatch.setattr(bounded_provider,"get_settings",lambda:settings())
    with pytest.raises(ExtractionSafetyError,match="HTTPS public video hosts"):bounded_provider.extract("project","content_1",platform,"https://example.invalid")


def test_minimal_api_and_worker_profiles_share_actual_execution_policy():
    from app.core.configuration_preflight import audit
    common=dict(_env_file=None,ENVIRONMENT="production",DATABASE_URL="postgresql://fixture@db.invalid/db?sslmode=require",REDIS_URL="rediss://redis.invalid:6380/0",QDRANT_URL="https://qdrant.invalid",QDRANT_API_KEY="offline-only")
    api=Settings(**common,SUPABASE_URL="https://fixture.supabase.co",SUPABASE_JWT_ISSUER="https://fixture.supabase.co/auth/v1",SUPABASE_JWKS_URL="https://fixture.supabase.co/auth/v1/.well-known/jwks.json",CORS_ORIGINS="https://creator.invalid")
    worker=Settings(**common,SERVICE_ROLE="worker")
    assert audit(api,release=True)["status"]==audit(worker,release=True)["status"]=="PASS"
    assert audit(api)["shared_configuration_sha256"]==audit(worker)["shared_configuration_sha256"]

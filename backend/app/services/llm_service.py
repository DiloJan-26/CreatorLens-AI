from app.core.config import setting_value
from functools import lru_cache
from app.core.model_policy import model_configuration_error, require_supported_model

from langchain_google_genai import ChatGoogleGenerativeAI

from app.core.config import get_settings
from app.models.chat import LLMGenerationTestResponse, LLMHealthResponse


class LLMConfigurationError(Exception):
    """Raised when the configured LLM provider cannot be initialized."""


SUPPORTED_PROVIDER = "gemini"


def get_llm(
    streaming: bool = False,
    temperature: float | None = None,
    max_output_tokens: int | None = None,
    max_retries: int | None = None,
    timeout: float | None = None,
) -> ChatGoogleGenerativeAI:
    settings = get_settings()
    error=model_configuration_error(settings)
    if error:raise LLMConfigurationError(error)
    from app.services.provider_admission import active_operation
    if getattr(settings,"provider_emergency_stop",True) or active_operation.get() is None:
        raise LLMConfigurationError("Provider execution requires emergency-stop clearance and durable authorized admission.")
    from app.core.access import require_principal
    from fastapi import HTTPException
    try:require_principal()
    except HTTPException:
        raise LLMConfigurationError("Provider execution requires a verified user context.") from None
    provider = settings.llm_provider.strip().lower()

    if provider != SUPPORTED_PROVIDER:
        raise LLMConfigurationError(f"Unsupported LLM provider: {settings.llm_provider}.")

    if not (settings.gemini_api_key or "").strip():
        raise LLMConfigurationError("GEMINI_API_KEY is missing.")

    limit=settings.llm_max_output_tokens if max_output_tokens is None else max_output_tokens
    if type(limit) is not int or not 1<=limit<=8192:raise LLMConfigurationError('Output-token limit must be between 1 and 8192.')
    if max_retries not in {None,0}:raise LLMConfigurationError('Automatic provider retries are disabled.')
    if timeout is not None and not 0<timeout<=65:raise LLMConfigurationError('Inference timeout must be bounded by 65 seconds.')
    return _get_gemini_llm(
        model=settings.llm_model,
        temperature=(
            settings.llm_temperature if temperature is None else temperature
        ),
        max_output_tokens=(
            settings.llm_max_output_tokens
            if max_output_tokens is None
            else max_output_tokens
        ),
        google_api_key=settings.gemini_api_key,
        streaming=streaming,
        max_retries=0, timeout=setting_value(settings,'llm_timeout_seconds') if timeout is None else timeout,
    )


def check_llm_configured() -> LLMHealthResponse:
    settings = get_settings()
    provider = settings.llm_provider.strip().lower() or SUPPORTED_PROVIDER

    if provider != SUPPORTED_PROVIDER:
        return LLMHealthResponse(
            status="error",
            provider=settings.llm_provider,
            model=settings.llm_model,
            configured=False,
            message="Unsupported LLM provider.",
        )

    if not (settings.gemini_api_key or "").strip():
        return LLMHealthResponse(
            status="not_configured",
            provider=provider,
            model=settings.llm_model,
            configured=False,
            message="GEMINI_API_KEY is missing.",
        )

    error=model_configuration_error(settings)
    if error or getattr(settings,"provider_emergency_stop",True):
        return LLMHealthResponse(status="not_configured",provider=provider,model=settings.llm_model,configured=False,
            message=error or "External provider execution is suspended; existing results remain available.")
    # Configuration-only GET: no client initialization, model call or admission.
    return LLMHealthResponse(
        status="ok",
        provider=provider,
        model=settings.llm_model,
        configured=True,
    )


async def run_llm_generation_test(prompt: str) -> LLMGenerationTestResponse:
    settings = get_settings()
    provider = settings.llm_provider.strip().lower() or SUPPORTED_PROVIDER
    safe_prompt = prompt.strip() or (
        "In one sentence, say that Gemini is connected for CreatorLens AI."
    )

    try:
        llm = get_llm(
            streaming=False,
            temperature=0.2,
            max_output_tokens=setting_value(settings,'diagnostic_max_output_tokens'), max_retries=0, timeout=setting_value(settings,'llm_timeout_seconds'),
        )
        response = await _tracked_diagnostic_invoke(llm,safe_prompt,settings.llm_model)
        generated_text = _message_text(response).strip()

        if not generated_text:
            raise RuntimeError("Empty Gemini generation response.")

        return LLMGenerationTestResponse(
            status="ok",
            provider=provider,
            model=settings.llm_model,
            generated_text=generated_text,
            message=None,
        )
    except Exception:
        return LLMGenerationTestResponse(
            status="error",
            provider=provider,
            model=settings.llm_model,
            generated_text=None,
            message=(
                "Configured model failed. Check AI Studio access or set LLM_MODEL "
                "to an available Gemini model."
            ),
        )


@lru_cache
def _get_gemini_llm(
    model: str,
    temperature: float,
    max_output_tokens: int,
    google_api_key: str,
    streaming: bool,
    max_retries: int | None = None,
    timeout: float | None = None,
) -> ChatGoogleGenerativeAI:
    require_supported_model(model)
    options = {"max_retries":0 if max_retries is None else max_retries}
    return ChatGoogleGenerativeAI(
        model=model,
        temperature=temperature,
        max_output_tokens=max_output_tokens,
        google_api_key=google_api_key,
        streaming=streaming,
        timeout=timeout, vertexai=False, **options,
    )


def _message_text(message: object) -> str:
    content = getattr(message, "content", "")

    if isinstance(content, str):
        return content

    if isinstance(content, list):
        parts: list[str] = []

        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])

        return "".join(parts)

    return ""


async def _tracked_diagnostic_invoke(llm, prompt, model, *, project_id=None, timeout=None, expected_text=None):
    """Instrument the existing explicit diagnostic, without any fabricated project."""
    from time import perf_counter
    from datetime import datetime, UTC
    import asyncio
    from app.llm.token_usage import TokenUsage,parse_token_usage
    from app.llm.operation_telemetry import outcome_metadata
    from app.services.llm_observability_service import start_llm_run,complete_llm_run,fail_llm_run,record_cost_event,annotate_operation
    from app.services.provider_admission import active_operation
    admitted_operation_id = active_operation.get()
    run=start_llm_run(project_id=project_id,llm_provider='gemini',llm_model=model,prompt_name='diagnostic_generation',prompt_version='1.0.0',
        operation_type='diagnostic_generation',execution_mode='runtime',provider_invocation_count=0)
    from app.llm.tracing import trace_span
    usage=TokenUsage();started=perf_counter();latency=None;span=None;inference_at=None
    response = None
    try:
        with trace_span('creatorlens.diagnostic_generation',run_type='llm',inputs={'message_count':1},
            metadata={'operation_type':'diagnostic_generation','operation_version':'1.0.0','execution_mode':'runtime','llm_model':model}) as span:
            inference_at=datetime.now(UTC)
            invocation_started=perf_counter()
            try:
                from langsmith import tracing_context
                with tracing_context(enabled=False):
                    if timeout is None:
                        response=await llm.ainvoke(prompt)
                    else:
                        response=await asyncio.wait_for(llm.ainvoke(prompt),timeout=timeout)
            finally:
                latency=round((perf_counter()-invocation_started)*1000)
        usage=parse_token_usage(response)
        if not _message_text(response).strip():raise ValueError('Empty diagnostic response.')
        valid = expected_text is None or _message_text(response).strip().rstrip(".! ").upper() == expected_text.upper()
        metadata = outcome_metadata("diagnostic_passed" if valid and expected_text is not None else "diagnostic_response" if valid else "diagnostic_failed",failure_category=None if valid else "unexpected_response")
        metadata["provider_response_received"] = response is not None
        if valid:
            complete_llm_run(run,usage=usage,llm_latency_ms=latency,provider_invocation_count=1,langsmith_trace_id=span.trace_id,telemetry=metadata)
        else:
            fail_llm_run(run,error_code="DIAGNOSTIC_UNEXPECTED_RESPONSE",usage=usage,llm_latency_ms=latency,provider_invocation_count=1,langsmith_trace_id=span.trace_id,telemetry=metadata)
        return response
    except BaseException as error:
        from app.services.llm_diagnostic_service import provider_failure
        category = "cancelled" if isinstance(error, asyncio.CancelledError) else provider_failure(error)[0]
        latency=latency if latency is not None else round((perf_counter()-started)*1000)
        # This observing flag is independent of whether the current accounting
        # policy is allowed to settle the provider operation as completed.
        error.provider_response_received = response is not None
        fail_llm_run(run,error_code='DIAGNOSTIC_GENERATION_FAILED',usage=usage,llm_latency_ms=latency,provider_invocation_count=1,langsmith_trace_id=getattr(span,'trace_id',None),telemetry={
            **outcome_metadata("diagnostic_failed", failure_category=category),
            "provider_response_received": response is not None,
        })
        raise
    finally:
        record_cost_event(llm_run_id=run,project_id=project_id,llm_provider='gemini',llm_model=model,usage=usage,
                          provider_invocation_count=1,inference_at=inference_at,admitted_operation_id=admitted_operation_id)
        annotate_operation(run,usage=usage,end_to_end_latency_ms=round((perf_counter()-started)*1000),provider_invocation_count=1)

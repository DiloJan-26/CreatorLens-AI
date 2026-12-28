from app.core.config import setting_value
from fastapi import HTTPException
from datetime import datetime, UTC
import json
import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from time import perf_counter
from typing import Any
from functools import partial

from anyio import CancelScope, CapacityLimiter, fail_after, to_thread
from anyio.lowlevel import checkpoint_if_cancelled
from httpx import TimeoutException as HttpxTimeout
from langchain_core.messages import HumanMessage, SystemMessage

from app.core.config import get_settings
from app.core.failures import Failure, classify_failure
from app.core.http_errors import stream_error
from app.core.logging import bind_diagnostics, report_failure
from app.db.session import database_session
from app.services.llm_observability_service import annotate_operation, intelligence_policy_metadata
from app.llm.token_usage import TokenUsage, parse_token_usage
from app.llm.operation_telemetry import outcome_metadata
from app.llm.assistant_grounding import delivered_citations, suggestion_coverage
from app.llm.native_generation import SCHEMA_VERSION, decode_native_answer, prepare_native_assistant, provider_schema_bytes
from app.llm.tracing import build_trace_metadata, trace_span
from app.llm.structured_output_service import (
    fallback_structured_answer,
    render_structured_answer,
    validate_structured_answer,
)
from app.llm.structured_outputs import (
    ComparisonAnswer,
    EvidenceItem,
    MetricAnswer,
    MultiPartAnswer,
    RecommendationAnswer,
    StructuredAnswer,
    StructuredAnswerType,
)
from app.models.chat import ChatMessage, ChatStreamRequest, Citation
from app.rag.conversation_resolution import HISTORY_LIMIT, scoped_history
from app.rag.assistant_prompt import PreparedAssistantPrompt, _answer_type_for_intent, build_prompt_frame, build_system_prompt
from app.rag.evidence_manifest import EvidenceBudgetError
from app.rag.routing_answers import preserve_mixed_excerpt
from app.rag.context_builder import (
    RagContextProjectNotFoundError,
    RagContextValidationError,
    build_direct_answer_if_possible,
    build_rag_context,
)
from app.rag.retrieval_service import RetrievalProjectNotFoundError, RetrievalValidationError
from app.services.chat_memory_service import (
    ChatProjectNotFoundError,
    ChatSessionNotFoundError,
    ChatValidationError,
    add_message,
    create_or_get_session,
    get_recent_messages,
)
from app.services.llm_service import LLMConfigurationError, get_llm
from app.services.qdrant_service import QdrantConfigurationError
from app.services.llm_observability_service import (
    complete_llm_run,
    fail_llm_run,
    get_project_runtime_signals,
    record_cost_event,
    start_llm_run,
)
from app.services.storage_compat_service import save_chat_citations
from app.services.chat_submissions import SUBMISSION_TIMEOUT_SECONDS, Submission, record_result


logger = logging.getLogger(__name__)

# Keep SSE context preparation off the event loop while preserving its
# previous one-at-a-time execution per API process.
_stream_context_limiter = CapacityLimiter(1)


async def stream_submission(submission: Submission, request: ChatStreamRequest) -> AsyncIterator[str]:
    session_id = submission.session_id
    yield sse_event("submission", {
        "session_id": session_id, "submission_id": str(request.submission_id),
        "remaining": submission.remaining, "message_id": submission.user_message_id,
        "status": "running" if submission.result is None else submission.result["status"],
    })
    if not submission.accepted:
        result = submission.result
        if result is None:
            yield sse_event("done", {"session_id": session_id, "status": "running"})
            return
        if result.get("answer"):
            yield sse_event("token", {"text": result["answer"]})
            yield sse_event("citations", {"citations": result["citations"]})
        if result.get("error"):
            yield sse_event("error", result["error"])
        yield sse_event("done", {"session_id": session_id, "status": result["status"]})
        return

    tokens = []
    citations = []
    output = []
    error = None
    completed = False
    partial_result = False
    try:
        with fail_after(SUBMISSION_TIMEOUT_SECONDS):
            async with aclosing(stream_chat_answer(submission.project_id, request, submission=submission)) as stream:
                async for item in stream:
                    header, data = item.splitlines()[:2]
                    name = header.removeprefix("event: ")
                    payload = json.loads(data.removeprefix("data: "))
                    if name in {"trace", "structured_answer"}:
                        output.append(item)
                    elif name == "token":
                        tokens.append(payload["text"])
                        output.append(item)
                    elif name == "citations":
                        citations = payload["citations"]
                        output.append(item)
                    elif name == "error":
                        error = payload
                    elif name == "done":
                        completed = True
                        partial_result = payload["status"] == "partial"
    except TimeoutError:
        error = {"code": "ASSISTANT_TIMEOUT", "message": "The Assistant could not finish this prompt in time."}
    finally:
        with CancelScope(shield=True):
            if not completed and not error:
                error = {"code": "ASSISTANT_INTERRUPTED", "message": "The Assistant response was interrupted."}
            answer = "".join(tokens).strip() if completed or citations else ""

            def persist():
                with database_session(purpose="assistant_prompt_result") as session:
                    return record_result(session, submission, answer=answer, citations=citations, error=error,
                                         partial=partial_result)

            try:
                saved = await to_thread.run_sync(persist)
            except Exception as exc:
                report_failure(logger, "assistant.result_recording_failed",
                               Failure("ASSISTANT_RESULT_RECORDING_FAILED", "assistant", "answer_persistence",
                                       "The accepted response could not be saved."),
                               exc, project_id=submission.project_id, chat_session_id=session_id)
                saved = None
    if saved is None:
        yield sse_event("error", {"message": "The response could not be saved. Reconnect to check this prompt."})
        yield sse_event("done", {"session_id": session_id, "status": "running"})
        return
    if saved and answer:
        for item in output:
            yield item
    if not saved:
        error = {"code": "ASSISTANT_SUBMISSION_INACTIVE", "message": "This prompt is no longer active. Check its saved status."}
    if error:
        yield sse_event("error", error)
    disposition = ("partial" if error or partial_result else "complete") if saved and answer else "failed"
    yield sse_event("done", {"session_id": session_id, "status": disposition})


async def stream_chat_answer(
    project_id: str,
    request: ChatStreamRequest,
    *,
    submission: Submission | None = None,
) -> AsyncIterator[str]:
    request_started = perf_counter()
    provider_invocations = 0
    inference_at = None
    admitted_operation = None
    cost_recorded = False
    context_ms = None
    direct_started = None
    operation_outcome = "failed"
    failure_category = None
    answer_validation = None
    generation_metadata = None
    provider_response_received = False
    assistant_answer = ""
    session_id = request.session_id
    citations: list[Citation] = []
    settings = get_settings()
    llm_run_id: str | None = None
    usage = TokenUsage()
    llm_latency_ms: int | None = None
    langsmith_trace_id: str | None = None

    def persist_cost() -> bool:
        deterministic = direct_started is not None
        return record_cost_event(
            llm_run_id=llm_run_id,
            project_id=project_id,
            llm_provider="internal" if deterministic else settings.llm_provider,
            llm_model="deterministic_metric_answer" if deterministic else settings.llm_model,
            usage=usage,
            provider_invocation_count=provider_invocations,
            inference_at=inference_at,
            admitted_operation_id=admitted_operation,
        )
    root_trace_context: Any = None
    root_trace: Any = None
    trace_status = "error"
    settlement_failed = False
    stage = "session"

    def finalize_optional(event, callback):
        try:
            callback()
        except Exception as exc:
            report_failure(logger, event, Failure(
                "CHAT_TELEMETRY_FAILED", "assistant", "finalization", "Optional chat diagnostics could not finish."),
                exc, level=logging.WARNING, project_id=project_id, chat_session_id=session_id, llm_run_id=llm_run_id)

    try:
        question = request.message.strip()

        if not question:
            raise ChatValidationError("Message must not be empty.")

        if submission:
            session_id = submission.session_id
        else:
            session_id = create_or_get_session(project_id=project_id, session_id=session_id).session_id
        bind_diagnostics(project_id=project_id, chat_session_id=session_id)
        root_trace_context = trace_span(
            "creatorlens.rag_response",
            inputs={"project_id": project_id, "question_length": len(question)},
            metadata=build_trace_metadata(
                project_id=project_id,
                session_id=session_id,
                llm_model=settings.llm_model,
            ),
        )
        root_trace = root_trace_context.__enter__()
        langsmith_trace_id = root_trace.trace_id

        # Take the authorized snapshot before appending this turn.
        stage = "conversation_persistence"
        recent_messages = scoped_history(
            [message for message in get_recent_messages(
                project_id=project_id, session_id=session_id, limit=HISTORY_LIMIT + int(submission is not None),
            ) if submission is None or message.message_id != submission.user_message_id],
            project_id,
            session_id,
        )
        if submission is None:
            add_message(project_id=project_id, session_id=session_id, role="user", content=question)
        stage = "context_preparation"
        with trace_span(
            "creatorlens.retrieval",
            run_type="retriever",
            inputs={"project_id": project_id, "question_length": len(question)},
            metadata=build_trace_metadata(
                project_id=project_id,
                session_id=session_id,
            ),
        ) as retrieval_trace:
            context_started = perf_counter()
            rag_context = await to_thread.run_sync(
                partial(
                    build_rag_context,
                    project_id=project_id,
                    message=question,
                    recent_messages=recent_messages,
                    session_id=session_id,
                    **({"objective": request.objective} if request.objective is not None else {}),
                ),
                limiter=_stream_context_limiter,
                abandon_on_cancel=submission is not None,
            )
            await checkpoint_if_cancelled()
            if langsmith_trace_id is None:
                langsmith_trace_id = retrieval_trace.trace_id
            retrieval_trace.set_outputs(
                {
                    "retrieval_run_id": rag_context.retrieval_run_id,
                    "retrieval_latency_ms": rag_context.retrieval_latency_ms,
                    "retrieved_chunk_count": rag_context.retrieved_chunk_count,
                    "source_balance": rag_context.source_balance,
                }
            )
        context_ms = round((perf_counter()-context_started)*1000)
        direct_check_started = perf_counter()
        direct_answer = build_direct_answer_if_possible(
            project_id=project_id,
            message=question,
            rag_context=rag_context,
        )

        if direct_answer is not None:
            operation_outcome = "deterministic_answer"
            direct_started = direct_check_started
            prompt_name = "deterministic_metric_answer"
            prompt_version = "2.0.0"
            runtime_signals = get_project_runtime_signals(project_id)
            usage = TokenUsage(input_tokens=0, output_tokens=0, total_tokens=0)
            llm_run_id = start_llm_run(
                project_id=project_id,
                session_id=session_id,
                retrieval_run_id=rag_context.retrieval_run_id,
                llm_provider="internal",
                llm_model="deterministic_metric_answer",
                operation_type="deterministic_metric_answer", execution_mode="runtime", provider_invocation_count=0,
                telemetry=intelligence_policy_metadata(rag_context.intelligence),
                prompt_name=prompt_name,
                prompt_version=prompt_version,
                retrieved_chunk_count=rag_context.retrieved_chunk_count,
                source_balance=rag_context.source_balance,
            )
            assistant_answer = str(direct_answer["answer"]).strip()
            citations = [
                citation
                for citation in direct_answer["citations"]
                if isinstance(citation, Citation)
            ]
            structured_answer = _structured_direct_answer(
                answer=assistant_answer,
                intent=rag_context.intent,
                citations=citations,
                canonical_answer=direct_answer.get("structured_answer"),
            )
            yield sse_event(
                "trace",
                _trace_payload(
                    mode="direct_metric_answer",
                    model="deterministic_metric_answer",
                    intent=rag_context.intent,
                    rag_context=rag_context,
                    recent_messages=recent_messages,
                    citations=citations,
                    structured_answer_type=structured_answer.answer_type,
                    prompt_name=prompt_name,
                    prompt_version=prompt_version,
                    fallback_used=False,
                ),
            )
            yield _structured_answer_event(
                structured_answer,
                prompt_name=prompt_name,
                prompt_version=prompt_version,
                fallback_used=False,
                warnings=[],
            )

            for token in _direct_answer_tokens(assistant_answer):
                yield sse_event("token", {"text": token})

            stage = "answer_persistence"
            if submission is None:
                _persist_answer(project_id=project_id, session_id=session_id,
                                content=assistant_answer, citations=citations)
            complete_llm_run(
                llm_run_id,
                usage=usage, provider_invocation_count=provider_invocations,
                retrieval_latency_ms=rag_context.retrieval_latency_ms,
                llm_latency_ms=0,
                retrieved_chunk_count=rag_context.retrieved_chunk_count,
                source_balance=rag_context.source_balance,
                cache_hit=runtime_signals.cache_hit,
                cache_miss=runtime_signals.cache_miss,
                transcript_provider=runtime_signals.transcript_provider,
                transcript_fallback_used=runtime_signals.transcript_fallback_used,
                embedding_reused=runtime_signals.embedding_reused,
                langsmith_trace_id=langsmith_trace_id,
            )
            cost_recorded = persist_cost()
            yield sse_event(
                "citations",
                {"citations": [citation.model_dump() for citation in citations]},
            )
            yield sse_event(
                "done",
                {
                    "session_id": session_id,
                    "status": "complete",
                },
            )
            trace_status = "complete"
            return

        manifest = rag_context._evidence_manifest
        citations = list(manifest.entries) if manifest else rag_context.citations
        resolved_request = rag_context._request_plan
        prepared = rag_context._prepared_prompt
        if prepared is None:
            # Compatibility for callers supplying an already constructed context.
            frame = build_prompt_frame(question, rag_context.intent, rag_context.structured_context, recent_messages,
                                       request=resolved_request, intelligence=rag_context.intelligence, citations=citations)
            catalog = json.dumps([c.model_dump(mode="json") for c in citations], ensure_ascii=False)
            prepared = PreparedAssistantPrompt(frame.prompt, frame.question, frame.messages(catalog))
        prompt, effective_question, messages = prepared.prompt, prepared.question, prepared.messages
        answer_type = prompt.answer_type
        prompt_context_summary = _prompt_context_summary(
            rag_context=rag_context, history_message_count=len(recent_messages), citation_count=len(citations),
        )
        with trace_span(
            "creatorlens.prompt",
            run_type="prompt",
            inputs={"answer_type": answer_type.value},
            metadata=build_trace_metadata(
                project_id=project_id,
                session_id=session_id,
                intent=rag_context.intent,
                retrieval_run_id=rag_context.retrieval_run_id,
                llm_model=settings.llm_model,
                retrieved_chunk_count=rag_context.retrieved_chunk_count,
                source_balance=rag_context.source_balance,
            ),
        ) as prompt_trace:
            prompt_trace.set_outputs(
                {"prompt_name": prompt.name, "prompt_version": prompt.version}
            )
        runtime_signals = get_project_runtime_signals(project_id)
        from app.services.provider_admission import admit_current,active_operation
        llm_run_id = start_llm_run(
            project_id=project_id,
            session_id=session_id,
            retrieval_run_id=rag_context.retrieval_run_id,
            llm_provider=settings.llm_provider,
            llm_model=settings.llm_model,
            operation_type="rag_assistant_generation", execution_mode="runtime", provider_invocation_count=0,
            telemetry=intelligence_policy_metadata(rag_context.intelligence),
            prompt_name=prompt.name,
            prompt_version=prompt.version,
            retrieved_chunk_count=rag_context.retrieved_chunk_count,
            source_balance=rag_context.source_balance,
        )
        stage = "provider_admission"
        bind_diagnostics(retrieval_run_id=rag_context.retrieval_run_id, llm_run_id=llm_run_id)
        admitted_operation = admit_current(
            project_id, "assistant", **({"assistant_submission_key": submission.key} if submission else {}),
        )
        stage = "native_generation"
        provider_handle = active_operation.set(admitted_operation)
        bind_diagnostics(provider_operation_id=admitted_operation, provider=settings.llm_provider)
        annotate_operation(llm_run_id,telemetry={"provider_operation_id":admitted_operation})
        llm = get_llm(streaming=False, max_retries=0, timeout=setting_value(settings,'llm_timeout_seconds'), max_output_tokens=setting_value(settings,'assistant_max_output_tokens'))
        thinking_level = setting_value(settings, "assistant_thinking_level")
        generation_metadata = {
            "mode": "gemini_native_json_schema", "schema_version": SCHEMA_VERSION,
            "schema_bytes": provider_schema_bytes(answer_type), "structure": "not_invoked",
            "thinking_level": thinking_level, "max_output_tokens": llm.max_output_tokens,
        }
        provider_failure = False
        response = None
        _maybe_debug_prompt(
            messages=messages,
            prompt_context_summary=prompt_context_summary,
        )
        yield sse_event(
            "trace",
            _trace_payload(
                mode="gemini_structured_answer",
                model=settings.llm_model,
                intent=rag_context.intent,
                rag_context=rag_context,
                recent_messages=recent_messages,
                citations=citations,
                prompt_context_summary=prompt_context_summary,
                structured_answer_type=answer_type,
                prompt_name=prompt.name,
                prompt_version=prompt.version,
            ),
        )

        from app.services.provider_admission import check_input
        check_input(messages)
        invoke = prepare_native_assistant(llm, messages, answer_type, thinking_level=thinking_level)
        llm_started_at = None
        with trace_span(
            "creatorlens.llm",
            run_type="llm",
            inputs={
                "message_count": len(messages),
                "prompt_name": prompt.name,
                "prompt_version": prompt.version,
            },
            metadata=build_trace_metadata(
                project_id=project_id,
                session_id=session_id,
                intent=rag_context.intent,
                retrieval_run_id=rag_context.retrieval_run_id,
                prompt_name=prompt.name,
                prompt_version=prompt.version,
                llm_model=settings.llm_model,
                retrieved_chunk_count=rag_context.retrieved_chunk_count,
                source_balance=rag_context.source_balance,
            ),
        ) as llm_trace:
            try:
                from langsmith import tracing_context
                with tracing_context(enabled=False):
                    inference_at = datetime.now(UTC)
                    llm_started_at = perf_counter()
                    provider_invocations += 1
                    response = await asyncio.wait_for(invoke(), timeout=setting_value(settings,'llm_timeout_seconds')+setting_value(settings,'inference_deadline_grace_seconds'))
                    provider_response_received = True
            except Exception as provider_error:
                from app.services.llm_diagnostic_service import provider_failure as classify_provider_failure
                failure_category = 'timeout' if isinstance(provider_error, HttpxTimeout) else classify_provider_failure(provider_error)[0]
                remote_response = getattr(provider_error, "response", None)
                status = getattr(remote_response, "status_code", None) or getattr(provider_error, "code", None)
                report_failure(logger, "assistant.provider_attempt_failed", Failure(
                    "PROVIDER_TIMEOUT" if failure_category == "timeout" else "NATIVE_GENERATION_FAILED",
                    "assistant", "native_generation", "The provider attempt did not return a usable answer.",
                    dispatch="sent" if remote_response is not None else "unknown",
                    response_received=True if remote_response is not None else None,
                    outcome="unknown", retryable=False, provider=settings.llm_provider,
                    provider_operation_id=admitted_operation,
                    provider_status=status if isinstance(status, int) else None),
                    provider_error, level=logging.WARNING, project_id=project_id,
                    chat_session_id=session_id, llm_run_id=llm_run_id)
                if rag_context.intelligence is None:
                    raise
                provider_failure = True
            finally:
                llm_latency_ms = None if llm_started_at is None else max(
                    0,
                    round((perf_counter() - llm_started_at) * 1000),
                )
            usage = parse_token_usage(response)
            generation_metadata["thinking_tokens"] = usage.thinking_tokens
            if langsmith_trace_id is None and llm_trace.trace_id:
                langsmith_trace_id = llm_trace.trace_id
            llm_trace.set_outputs(
                {
                    "llm_latency_ms": llm_latency_ms,
                    "input_tokens": usage.input_tokens,
                    "output_tokens": usage.output_tokens,
                    "total_tokens": usage.total_tokens,
                    "thinking_tokens": usage.thinking_tokens,
                }
            )
        if rag_context.intelligence is not None:
            from app.rag.intelligence_context import context_is_current
            if not context_is_current(rag_context.intelligence):
                rag_context.intelligence.update(status="evidence_changed",summary=None,citations=[],limitations=["Evidence changed while generating the explanation; retry the question."])
                citations=[]
        stage = "response_decoding"
        native = decode_native_answer(response, answer_type)
        generation_metadata.update(native.telemetry())
        validation_inputs = dict(
            citations=citations, canonical_context=rag_context.intelligence,
            question=effective_question, intent=rag_context.intent, resolved_request=resolved_request,
        )
        stage = "grounding"
        if native.answer is not None and rag_context.intelligence is not None:
            parsed = validate_structured_answer(native.answer, **validation_inputs)
            if native.invalid_sections:
                parsed.rejected_components += native.invalid_sections
                parsed.rejection_reasons["invalid_section_schema"] = native.invalid_sections
                parsed.warnings.append("Some generated sections were malformed and omitted.")
                if parsed.accepted_components:
                    parsed.grounding_outcome = "partial"
            generation_metadata.update(
                grounding=parsed.grounding_outcome,
                accepted_components=parsed.accepted_components,
                rejected_components=parsed.rejected_components,
                rejection_reasons=parsed.rejection_reasons,
            )
        else:
            warning = {
                "blocked": "The provider blocked the response. Current canonical information was retained.",
                "incomplete": "The provider returned an incomplete response. Current canonical information was retained.",
                "no_response": "Provider request failed; current canonical facts were returned without a generated explanation.",
                "accepted": "The authoritative context was unavailable, so generated claims were withheld.",
            }.get(native.status, "The native structured response could not be validated. Current canonical information was retained.")
            parsed = fallback_structured_answer(answer_type, warning, **validation_inputs)
            generation_metadata["grounding"] = "not_run"
        if native.answer is None and rag_context.intelligence and rag_context.intelligence["status"] == "ready":
            parsed.answer = preserve_mixed_excerpt(parsed.answer, resolved_request, citations)
        citations = delivered_citations(parsed.answer, citations) if rag_context.intelligence is not None else []
        answer_validation = None if provider_failure else parsed
        operation_outcome = "provider_fallback" if provider_failure else "validation_fallback" if parsed.used_fallback else "validation_warning" if parsed.warnings else "validated_answer"
        generation_metadata["classification"] = operation_outcome
        structured_answer = parsed.answer
        assistant_answer = render_structured_answer(structured_answer)
        if isinstance(structured_answer, MultiPartAnswer):
            visible = [section for section in structured_answer.sections if not section._support_only]
            generation_metadata.update(
                rendered_components=len(visible) + len(structured_answer.facts),
                rendered_fallback_components=sum(section._evidence_fallback for section in visible),
                suggestions=suggestion_coverage(structured_answer, resolved_request)[:24] if resolved_request else [],
            )

        if parsed.used_fallback or parsed.warnings:
            logger.warning(
                "Structured chat output required recovery project_id=%s "
                "session_id=%s answer_type=%s fallback=%s warning_count=%d",
                project_id,
                session_id,
                answer_type.value,
                parsed.used_fallback,
                len(parsed.warnings),
            )

        yield _structured_answer_event(
            structured_answer,
            prompt_name=prompt.name,
            prompt_version=prompt.version,
            fallback_used=parsed.used_fallback,
            warnings=parsed.warnings,
        )

        for token in _direct_answer_tokens(assistant_answer):
            yield sse_event("token", {"text": token})

        stage = "answer_persistence"
        if submission is None:
            _persist_answer(
                project_id=project_id,
                session_id=session_id,
                content=assistant_answer.strip() or "I could not generate a grounded answer from the available context.",
                citations=citations,
            )

        if provider_failure:
            fail_llm_run(llm_run_id,error_code="ASSISTANT_PROVIDER_FAILURE",usage=usage, provider_invocation_count=provider_invocations,
                retrieval_latency_ms=rag_context.retrieval_latency_ms,llm_latency_ms=llm_latency_ms,
                langsmith_trace_id=langsmith_trace_id)
        else:
            complete_llm_run(
                llm_run_id,
                usage=usage, provider_invocation_count=provider_invocations,
                retrieval_latency_ms=rag_context.retrieval_latency_ms,
                llm_latency_ms=llm_latency_ms,
                retrieved_chunk_count=rag_context.retrieved_chunk_count,
                source_balance=rag_context.source_balance,
                cache_hit=runtime_signals.cache_hit,
                cache_miss=runtime_signals.cache_miss,
                transcript_provider=runtime_signals.transcript_provider,
                transcript_fallback_used=runtime_signals.transcript_fallback_used,
                embedding_reused=runtime_signals.embedding_reused,
                langsmith_trace_id=langsmith_trace_id,
            )
        cost_recorded = persist_cost()

        yield sse_event(
            "citations",
            {"citations": [citation.model_dump() for citation in citations]},
        )
        trace_status = "complete"
    except (
        ChatProjectNotFoundError,
        RagContextProjectNotFoundError,
        RetrievalProjectNotFoundError,
    ):
        fail_llm_run(
            llm_run_id,
            error_code="PROJECT_NOT_FOUND",
            usage=usage, provider_invocation_count=provider_invocations,
            llm_latency_ms=llm_latency_ms,
            langsmith_trace_id=langsmith_trace_id,
        )
        yield sse_event("error", {"message": "Project not found."})
    except ChatSessionNotFoundError:
        fail_llm_run(
            llm_run_id,
            error_code="CHAT_SESSION_NOT_FOUND",
            usage=usage, provider_invocation_count=provider_invocations,
            llm_latency_ms=llm_latency_ms,
            langsmith_trace_id=langsmith_trace_id,
        )
        yield sse_event("error", {"message": "Chat session not found."})
    except (
        ChatValidationError,
        RagContextValidationError,
        RetrievalValidationError,
    ) as exc:
        fail_llm_run(
            llm_run_id,
            error_code="CHAT_VALIDATION_FAILED",
            usage=usage, provider_invocation_count=provider_invocations,
            llm_latency_ms=llm_latency_ms,
            langsmith_trace_id=langsmith_trace_id,
        )
        yield sse_event("error", {"message": str(exc)})
    except QdrantConfigurationError:
        fail_llm_run(
            llm_run_id,
            error_code="QDRANT_NOT_CONFIGURED",
            usage=usage, provider_invocation_count=provider_invocations,
            llm_latency_ms=llm_latency_ms,
            langsmith_trace_id=langsmith_trace_id,
        )
        yield sse_event("error", {"message": "Qdrant is not configured."})
    except LLMConfigurationError as exc:
        failure_category = "configuration"
        fail_llm_run(
            llm_run_id,
            error_code="LLM_NOT_CONFIGURED",
            usage=usage, provider_invocation_count=provider_invocations,
            llm_latency_ms=llm_latency_ms,
            langsmith_trace_id=langsmith_trace_id,
        )
        yield sse_event("error", {"message": str(exc)})
    except EvidenceBudgetError as exc:
        operation_outcome = "rejected"
        failure_category = "input_budget"
        yield sse_event("error", {"message": str(exc), "status": 413})
    except HTTPException as exc:
        operation_outcome = "rejected"
        failure_category = "admission"
        fail_llm_run(llm_run_id,error_code="USAGE_ADMISSION_DENIED",usage=usage,provider_invocation_count=provider_invocations,llm_latency_ms=llm_latency_ms)
        failure = classify_failure(exc, Failure("USAGE_ADMISSION_DENIED", "assistant", "provider_admission",
                                                "This operation cannot run right now."))
        if stage == "provider_admission" and resolved_request and resolved_request.flexible:
            partial_answer = fallback_structured_answer(
                StructuredAnswerType.MULTI_PART, failure.public_message, citations=citations,
                canonical_context=rag_context.intelligence, question=question, intent=rag_context.intent,
                resolved_request=resolved_request,
            ).answer
            partial_citations = delivered_citations(partial_answer, citations)
            if partial_answer.facts or partial_answer.sections:
                yield sse_event("token", {"text": render_structured_answer(partial_answer)})
                yield sse_event("citations", {"citations": [c.model_dump() for c in partial_citations]})
        yield sse_event("error", stream_error(failure, headers=exc.headers))
    except Exception as exc:
        code = {"answer_persistence": "PERSISTENCE_FAILED", "conversation_persistence": "PERSISTENCE_FAILED",
                "context_preparation": "CONTEXT_PREPARATION_FAILED", "native_generation": "NATIVE_GENERATION_FAILED",
                "response_decoding": "GENERATION_DECODING_FAILED", "grounding": "GROUNDING_EXECUTION_FAILED"}
        failure = classify_failure(exc, Failure(code.get(stage, "CHAT_STREAM_FAILED"), "assistant",
                                                stage, "Could not stream chat answer."))
        operation_outcome = "failed"
        failure_category = "application_error"
        fail_llm_run(
            llm_run_id,
            error_code=failure.code,
            usage=usage, provider_invocation_count=provider_invocations,
            llm_latency_ms=llm_latency_ms,
            langsmith_trace_id=langsmith_trace_id,
        )
        report_failure(logger, "assistant.stream_failed", failure, exc, project_id=project_id,
                       chat_session_id=session_id, llm_run_id=llm_run_id)
        yield sse_event("error", stream_error(failure))
    except asyncio.CancelledError:
        operation_outcome = "cancelled"
        failure_category = "cancelled"
        fail_llm_run(llm_run_id,error_code='CHAT_CANCELLED',usage=usage,
            provider_invocation_count=provider_invocations,llm_latency_ms=llm_latency_ms)
        raise
    finally:
        if "provider_handle" in locals():
            from app.services.provider_admission import active_operation,finish
            try:
                finish(admitted_operation,known_response=provider_response_received,known_not_invoked=provider_invocations == 0)
            except Exception as exc:
                settlement_failed = True
                operation_outcome = "failed"
                failure_category = "application_error"
                report_failure(logger, "assistant.settlement_failed", Failure(
                    "PROVIDER_SETTLEMENT_FAILED", "assistant", "provider_settlement",
                    "Provider usage could not be recorded.", response_received=provider_response_received,
                    provider_operation_id=admitted_operation), exc, project_id=project_id,
                    chat_session_id=session_id, llm_run_id=llm_run_id)
            finally:
                active_operation.reset(provider_handle)
        if llm_run_id is not None:
            finalize_optional("assistant.telemetry_failed", lambda: annotate_operation(
                llm_run_id, usage=usage, provider_invocation_count=provider_invocations,
                telemetry={**outcome_metadata(operation_outcome,failure_category=failure_category or ("application_error" if operation_outcome=="failed" else None),validation=answer_validation),"provider_response_received":provider_response_received,
                           **({"native_generation": generation_metadata} if generation_metadata else {})},
                context_latency_ms=context_ms,end_to_end_latency_ms=round((perf_counter()-request_started)*1000),
                deterministic_latency_ms=round((perf_counter()-direct_started)*1000) if direct_started is not None else None))
            if not cost_recorded:
                finalize_optional("assistant.cost_telemetry_failed", persist_cost)
        if root_trace is not None:
            finalize_optional("assistant.trace_output_failed", lambda: root_trace.set_outputs({
                "status": "error" if settlement_failed else trace_status,
                "llm_run_id": llm_run_id,
                "citation_count": len(citations),
            }))
        if root_trace_context is not None:
            finalize_optional("assistant.trace_close_failed", lambda: root_trace_context.__exit__(None, None, None))

    # For an analytical turn, required persistence and the existing settlement
    # attempt both finish before the terminal event. The direct path returns above.
    if trace_status == "complete":
        if settlement_failed:
            yield sse_event("error", stream_error(Failure(
                "PROVIDER_SETTLEMENT_FAILED", "assistant", "provider_settlement",
                "The answer was interrupted while recording provider usage.")))
        else:
            partial_result = bool(resolved_request and resolved_request.flexible
                                  and (parsed.used_fallback or parsed.grounding_outcome == "partial"))
            yield sse_event("done", {"session_id": session_id, "status": "partial" if partial_result else "complete"})


def _persist_answer(*, project_id, session_id, content, citations):
    message = add_message(project_id=project_id, session_id=session_id, role="assistant", content=content)
    save_chat_citations(message_id=message.message_id, project_id=project_id, session_id=session_id,
                        citations=[citation.model_dump() for citation in citations])


def sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _trace_payload(
    mode: str,
    model: str,
    intent: str,
    rag_context: Any,
    recent_messages: list[ChatMessage],
    citations: list[Citation],
    prompt_context_summary: dict[str, int] | None = None,
    structured_answer_type: StructuredAnswerType | str | None = None,
    prompt_name: str | None = None,
    prompt_version: str | None = None,
    fallback_used: bool | None = None,
) -> dict[str, Any]:
    context_summary = prompt_context_summary or _prompt_context_summary(
        rag_context=rag_context,
        history_message_count=len(recent_messages),
        citation_count=len(citations),
    )

    payload: dict[str, Any] = {
        "mode": mode,
        "model": model,
        "intent": intent,
        "retrieved_sources": len(citations),
        "has_creator_insights": _has_creator_insights(rag_context),
        "has_structured_metadata": bool(rag_context.structured_context.strip()),
        "has_memory": bool(recent_messages),
        "prompt_context_summary": context_summary,
    }

    if getattr(rag_context,"intelligence",None):
        payload["objective"] = rag_context.intelligence["selected_objective"]
        payload["evidence_status"] = rag_context.intelligence["status"]
        payload["context_policy"] = rag_context.intelligence["policy_version"]
    if structured_answer_type is not None:
        payload["structured_answer_type"] = str(structured_answer_type)
    if prompt_name is not None:
        payload["prompt_name"] = prompt_name
    if prompt_version is not None:
        payload["prompt_version"] = prompt_version
    if fallback_used is not None:
        payload["fallback_used"] = fallback_used

    return payload


def _structured_answer_event(
    answer: StructuredAnswer,
    *,
    prompt_name: str,
    prompt_version: str,
    fallback_used: bool,
    warnings: list[str],
) -> str:
    return sse_event(
        "structured_answer",
        {
            "answer": answer.model_dump(mode="json"),
            "prompt": {
                "name": prompt_name,
                "version": prompt_version,
            },
            "fallback_used": fallback_used,
            "warnings": warnings,
        },
    )


def _structured_direct_answer(
    *,
    answer: str,
    intent: str,
    citations: list[Citation],
    canonical_answer: StructuredAnswer | None = None,
) -> StructuredAnswer:
    if canonical_answer is not None:
        return canonical_answer
    answer_type = _answer_type_for_intent(intent)
    evidence = [
        EvidenceItem(
            citation_label=citation.citation_label,
            claim="Supports the deterministic answer from extracted project data.",
            slot=(
                citation.slot
                if citation.slot in {"content_1", "content_2"}
                else None
            ),
            platform=citation.platform,
            source_type=citation.source_type,
            excerpt=citation.text,
        )
        for citation in citations
    ]
    limitations = _direct_answer_limitations(answer)

    if answer_type == StructuredAnswerType.METRIC:
        return MetricAnswer(
            summary=answer,
            evidence=evidence,
            limitations=limitations,
        )
    if answer_type == StructuredAnswerType.COMPARISON:
        return ComparisonAnswer(
            winner="insufficient_evidence",
            confidence=0.0,
            evidence=evidence,
            limitations=limitations
            or ["The deterministic answer does not provide a structured winner."],
        )
    return RecommendationAnswer(
        summary=answer,
        evidence=evidence,
        limitations=limitations,
    )


def _direct_answer_limitations(answer: str) -> list[str]:
    normalized = answer.lower()
    if any(word in normalized for word in ("unavailable", "incomplete", "missing")):
        return [
            "One or more public fields are unavailable; missing values were not estimated."
        ]
    return []


def _prompt_context_summary(
    rag_context: Any,
    history_message_count: int,
    citation_count: int,
) -> dict[str, int]:
    structured_context = rag_context.structured_context or ""
    retrieved_context = rag_context.retrieved_context or ""
    insight_context = _insight_context(structured_context)

    return {
        "structured_context_chars": len(structured_context),
        "retrieved_context_chars": len(retrieved_context),
        "insight_context_chars": len(insight_context),
        "history_message_count": history_message_count,
        "citation_count": citation_count,
    }


def _has_creator_insights(rag_context: Any) -> bool:
    return bool(getattr(rag_context,"intelligence",None)) or bool(_insight_context(rag_context.structured_context or ""))


def _insight_context(structured_context: str) -> str:
    marker = "Creator Insight Summary:"
    marker_index = structured_context.find(marker)

    if marker_index < 0:
        return ""

    return structured_context[marker_index:].strip()


def _maybe_debug_prompt(
    messages: list[SystemMessage | HumanMessage],
    prompt_context_summary: dict[str, int],
) -> None:
    if not get_settings().debug_rag_prompt:
        return

    print(
        "Prompt Context Preview:",
        json.dumps(
            {
                "message_count": len(messages),
                **prompt_context_summary,
            }
        ),
    )


def _direct_answer_tokens(answer: str) -> list[str]:
    lines = answer.splitlines()
    tokens: list[str] = []

    for index, line in enumerate(lines):
        suffix = "\n" if index < len(lines) - 1 else ""
        tokens.append(f"{line}{suffix}")

    return tokens or [answer]

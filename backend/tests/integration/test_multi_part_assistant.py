import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from app.insights import insight_service
from app.models.chat import ChatMessage, ChatSession, ChatStreamRequest
from app.models.rag import RetrieveResponse
from app.rag import chat_service, context_builder, intelligence_context
from app.services import provider_admission, storage_compat_service
from tests.integration.test_canonical_assistant_stream import decode
from tests.native_gemini_double import fake_native_llm, sdk_response
from tests.unit.test_observed_intelligence import evidence, item


METRICS = ("Which video performed better in terms of views and like rate? Compare the actual numbers and "
           "explain what we can and cannot conclude from these metrics.")
STORY = ("Compare how Reuters and Fireship explain why DeepSeek matters. Identify one strength of each storytelling "
         "approach and suggest one improvement for Reuters.")
REUTERS = "DeepSeek surprised the market with an inexpensive AI model."
FIRESHIP = "Let's walk through how DeepSeek uses reinforcement learning."


@pytest.fixture
def assistant(monkeypatch):
    first, q1 = evidence(REUTERS)
    second, q2 = evidence(FIRESHIP)
    project = {"id": "p", "content_items": [
        item(creator="Reuters", title="Why DeepSeek surprised markets", views=90328, likes=634,
             description=REUTERS, transcript_evidence=q1, duration_seconds=6),
        item("content_2", creator="Fireship", title="How DeepSeek works", views=3888647, likes=151699, comments=9369,
             description=FIRESHIP, transcript_evidence=q2, duration_seconds=6),
    ]}
    for module in (context_builder, intelligence_context):
        monkeypatch.setattr(module, "get_project_detail_record", lambda _: deepcopy(project))
    monkeypatch.setattr(insight_service, "get_transcript_segments",
                        lambda **kw: deepcopy(first if kw.get("slot") == "content_1" else second))
    monkeypatch.setattr(storage_compat_service, "get_rag_chunks", lambda _: [])
    calls = SimpleNamespace(retrieval=[], provider=[], admissions=[], context=[], history=[])

    def retrieve(project_id, request):
        calls.retrieval.append(request)
        return RetrieveResponse(project_id=project_id, query=request.query, total_results=0, results=[])

    def build(*args, **kwargs):
        context = context_builder.build_rag_context(*args, **kwargs)
        calls.context.append(context)
        return context

    monkeypatch.setattr(context_builder, "retrieve_project_chunks", retrieve)
    monkeypatch.setattr(chat_service, "build_rag_context", build)
    monkeypatch.setattr(chat_service, "create_or_get_session", lambda **_: ChatSession(
        session_id="s", project_id="p", created_at="now", updated_at="now",
    ))
    monkeypatch.setattr(chat_service, "add_message", lambda **kw: ChatMessage(
        message_id="message", session_id="s", project_id="p", role=kw["role"], content=kw["content"], created_at="now",
    ))
    monkeypatch.setattr(chat_service, "get_recent_messages", lambda **_: calls.history)
    monkeypatch.setattr(chat_service, "start_llm_run", lambda **_: "run")
    monkeypatch.setattr(chat_service, "get_project_runtime_signals", lambda _: SimpleNamespace(
        cache_hit=None, cache_miss=None, transcript_provider=None, transcript_fallback_used=None, embedding_reused=None,
    ))
    for name in ("annotate_operation", "complete_llm_run", "fail_llm_run", "record_cost_event", "save_chat_citations"):
        monkeypatch.setattr(chat_service, name, lambda *_, **__: None)
    monkeypatch.setattr(provider_admission, "admit_current", lambda *_: calls.admissions.append(True) or "fixture-admission")
    monkeypatch.setattr(provider_admission, "finish", lambda *_, **__: None)
    monkeypatch.setattr(provider_admission, "check_input", lambda *_: None)

    def run(message, model_answer=None):
        async def fake(messages):
            calls.provider.append(messages)
            if model_answer is None:
                pytest.fail("This request should use authoritative facts without Gemini.")
            return model_answer(calls.context[-1])

        monkeypatch.setattr(chat_service, "get_llm", lambda **_: fake_native_llm(fake))

        async def collect():
            return [decode(event) async for event in chat_service.stream_chat_answer("p", ChatStreamRequest(message=message))]

        events = asyncio.run(collect())
        assert not [payload for kind, payload in events if kind == "error"], events
        return next(value["answer"] for kind, value in events if kind == "structured_answer"), "".join(
            value["text"] for kind, value in events if kind == "token"
        )

    return calls, run


def test_exact_metrics_question(assistant):
    calls, run = assistant
    answer, text = run(METRICS)
    for value in ("90,328", "3,888,647", "634", "151,699", "0.70%", "3.90%", "9,369", "Unavailable"):
        assert value in text
    assert "cannot establish why" in text
    assert [fact["winner"] for fact in answer["facts"] if fact["answer_type"] == "comparison"] == ["content_2"] * 2
    assert not calls.admissions and not calls.provider and not calls.retrieval


def _section(context, *, operation, slot, text, kind="interpretation"):
    labels = context.intelligence["operation_evidence"][operation]
    citation = next(c for c in context.citations if c.slot == slot and c.citation_label in labels)
    return dict(operation=operation, kind=kind, text=text, anchor=citation.text, citation_labels=[citation.citation_label])


def test_exact_story_question_with_scoped_interpretation_and_experiment(assistant):
    calls, run = assistant

    def model(context):
        plan = context._request_plan
        assert plan.operations[-1].slots == ("content_1",)
        assert plan.operations[0].comparative
        sections = [
            _section(context, operation=1, slot="content_1", text="Reuters uses a market reaction to make the stakes tangible."),
            _section(context, operation=1, slot="content_2", text="Fireship makes the technology approachable by promising a walkthrough."),
            _section(context, operation=len(plan.operations), slot="content_1", kind="suggestion",
                     text="Try a brief visual that connects the market reaction to a concrete example."),
            _section(context, operation=1, slot="content_1", text="Fireship was boosted to 400% retention."),
            {"operation": "invalid", "text": "Malformed section"},
        ]
        for index, op in enumerate(plan.operations[:-1], start=1):
            if index != 1 and op.retrieves:
                sections.extend([
                    _section(context, operation=index, slot="content_1", text="Reuters establishes why the story matters to the market."),
                    _section(context, operation=index, slot="content_2", text="Fireship supplies a concrete technical lens."),
                ])
        return sdk_response(json.dumps({"sections": sections}))

    answer, text = run(STORY, model)
    assert len(calls.provider) == len(calls.admissions) == 1
    assert len(calls.retrieval) >= 2 and calls.retrieval[-1].slot == "content_1"
    assert "market reaction" in text and "walkthrough" in text and "brief visual" in text
    assert "wording change" not in text and "400%" not in text and "Malformed section" not in text
    assert {row["slot"] for row in answer["evidence"]} == {"content_1", "content_2"}


@pytest.mark.parametrize("message,reply", [
    ("What is retrieval-augmented generation?", "Retrieval-augmented generation supplements a model with relevant documents."),
    ("Explain DeepSeek R1 and its general significance.", "DeepSeek R1 helped popularize open-weight reasoning models."),
    ("Give me three creative ideas for my next AI video.", "Try a blind demo, a myth-busting episode, and a build-along."),
    ("What skills should an aspiring AI engineer develop?", "Learn programming, evaluation, data engineering, and deployment."),
])
def test_general_knowledge_uses_one_generation_without_project_citations(assistant, message, reply):
    calls, run = assistant
    answer, text = run(message, lambda _: sdk_response(json.dumps({"sections": [
        {"operation": 1, "kind": "background", "text": reply},
    ]})))
    assert reply in text and "General background" in text
    assert len(calls.provider) == len(calls.admissions) == 1
    assert not calls.retrieval and not answer["evidence"]


@pytest.mark.parametrize("finish", ["STOP", "MAX_TOKENS"])
def test_mixed_and_unavailable_parts_preserve_metrics(assistant, finish):
    calls, run = assistant
    message = ("Compare views and like rate. What is retrieval-augmented generation? "
               "Give me a creative video idea. Which video had better audience retention?")

    def model(context):
        general = [i for i, op in enumerate(context._request_plan.operations, 1) if op.action == "general"]
        assert len(general) == 2
        return sdk_response(json.dumps({"sections": [
            {"operation": general[0], "kind": "background", "text": "RAG supplies relevant reference material."},
            {"operation": general[1], "kind": "suggestion", "text": "Film a before-and-after search demonstration."},
            {"operation": general[1], "kind": "background", "text": "Fake project evidence.", "citation_labels": ["Made up"]},
        ]}), finish=finish)

    answer, text = run(message, model)
    assert "90,328" in text and "3.90%" in text and "no measurements" in text
    assert "Fake project evidence" not in text
    assert ("before-and-after" in text) == (finish == "STOP")
    assert {row["source_type"] for row in answer["evidence"]} == {"metadata"}
    assert len(calls.provider) == 1 and not calls.retrieval


def test_multiple_metrics_and_subquestions_have_no_fixed_operation_cap(assistant):
    calls, run = assistant
    answer, text = run("List Content 1's views. Show Content 2's likes. What is Content 1's comment count? "
                       "Report Content 2's like rate. Show Content 2's views. Give Content 1's likes.")
    assert len(calls.context[0]._request_plan.operations) == 6
    assert "90,328" in text and "3.90%" in text and "Unavailable" in text
    assert len(answer["facts"]) == 6 and not calls.provider


def test_owned_creator_followup_uses_prior_scope(assistant):
    calls, run = assistant
    calls.history.append(ChatMessage(
        message_id="earlier", session_id="s", project_id="p", role="user", created_at="2026-12-01T00:00:00Z",
        content="List Reuters' view count, and what does Reuters explain about DeepSeek?",
    ))
    run("How could I improve its explanation?", lambda context: sdk_response(json.dumps({"sections": [
        _section(context, operation=1, slot="content_1", kind="suggestion", text="Try a concise visual analogy."),
    ]})))
    assert calls.context[0]._request_plan.primary.slots == ("content_1",)
    assert len(calls.provider) == 1


def test_retrieval_failure_keeps_verified_metrics_and_limited_sources(assistant, monkeypatch):
    _, run = assistant

    def unavailable(**kwargs):
        raise RuntimeError("Synthetic unavailable embedding runtime.")

    monkeypatch.setattr(context_builder, "retrieve_project_chunks", unavailable)
    answer, text = run("Compare views and like rate. Summarize both videos.",
                       lambda _: sdk_response("{malformed"))
    assert "90,328" in text and "3.90%" in text
    assert "Some source retrieval was unavailable." in answer["limitations"]
    assert all(section["kind"] == "observation" for section in answer["sections"])

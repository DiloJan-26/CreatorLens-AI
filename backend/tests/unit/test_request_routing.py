
"""Exercise resolved turns through canonical context and the Assistant response boundary."""

from copy import deepcopy
import asyncio
import json
from tests.native_gemini_double import fake_native_llm
from types import SimpleNamespace

import pytest

from app.insights import insight_service
from app.llm.structured_output_service import parse_structured_output, render_structured_answer
from app.models.chat import ChatMessage, ChatSession, ChatStreamRequest
from app.models.rag import RetrieveResponse
from app.rag import chat_service, context_builder, intelligence_context
from app.rag.query_router import resolve_request
from app.services import provider_admission, storage_compat_service
from tests.unit.test_observed_intelligence import evidence, item


@pytest.fixture
def current(monkeypatch):
    text = "Hello everyone. Today we discuss dopamine and focus in the brain."
    segments, quality = evidence(text)
    project = dict(id="p", content_items=[
        item(comments=50, transcript_evidence=quality, duration_seconds=6),
        item("content_2", views=20000, likes=None, transcript_evidence=quality, duration_seconds=6),
    ])
    for module in (context_builder, intelligence_context):
        monkeypatch.setattr(module, "get_project_detail_record", lambda _: deepcopy(project))
    monkeypatch.setattr(insight_service, "get_transcript_segments", lambda **_: deepcopy(segments))
    monkeypatch.setattr(storage_compat_service, "get_rag_chunks", lambda _: [])
    calls = []

    def retrieve(*, project_id, request):
        calls.append(request)
        return RetrieveResponse(project_id=project_id, query=request.query, total_results=0, results=[])

    monkeypatch.setattr(context_builder, "retrieve_project_chunks", retrieve)
    return calls


@pytest.mark.parametrize("question,slots", [
    ("What does Content 1 suggest about making a routine easier to start?", ("content_1",)),
    ("What small decision does Content 2 suggest making today?", ("content_2",)),
    ("What does Content 1 suggest trimming?", ("content_1",)),
    ("What does Content 1 say about missing sleep?", ("content_1",)),
    ("What does Content 1 say about views?", ("content_1",)),
    ("What does Content 1 say about Content 2?", ("content_1",)),
    ("Show Content 1's opening", ("content_1",)),
    ("For Content 1, show its opening", ("content_1",)),
    ("Summarize Content 2 only", ("content_2",)),
    ("Compare both openings", ("content_1", "content_2")),
    ("Describe the beginning of the second video", ("content_2",)),
    ('What does the first video say about "views and suggest a new routine"?', ("content_1",)),
    ("Compare the advice in both transcripts", ("content_1", "content_2")),
])
def test_source_requests_reach_scoped_retrieval(current, question, slots):
    context = context_builder.build_rag_context("p", question)
    operation = context._request_plan.analytical
    assert operation.action == "source" and operation.slots == slots
    assert len(current) == 1 and current[0].slot == (slots[0] if len(slots) == 1 else None)
    assert current[0]._comparative == (len(slots) == 2)
    assert {c.slot for c in context.citations} <= set(slots)
    if operation.intent != "hook_analysis":
        direct = context_builder.build_direct_answer_if_possible("p", question, context)
        assert "enough source evidence" in direct["answer"]


@pytest.mark.parametrize("question,fields,slots,availability", [
    ("How many views does Content 1 have?", {"views"}, {"content_1"}, "confirmed"),
    ("Give me the first video's views and like rate", {"views", "like_rate"}, {"content_1"}, "confirmed"),
    ("What is Content 2's like count?", {"likes"}, {"content_2"}, "unavailable"),
    ("Give both videos' views and likes", {"views", "likes"}, {"content_1", "content_2"}, None),
    ("What is Content 1's comment rate?", {"comment_rate"}, {"content_1"}, "confirmed"),
    ("What is the comment rate?", {"comment_rate"}, {"content_1", "content_2"}, None),
    ("Who made the second video?", {"creator"}, {"content_2"}, None),
])
def test_canonical_fields_preserve_scope_and_absence(current, question, fields, slots, availability):
    context = context_builder.build_rag_context("p", question)
    result = context_builder.build_direct_answer_if_possible("p", question, context)["structured_answer"]
    assert not current
    assert {m.slot for m in result.metrics} == slots
    assert {m.name for m in result.metrics} == fields
    assert {c.slot for c in context.citations} == slots
    if availability:
        assert all(m.availability == availability for m in result.metrics)
    if availability == "unavailable":
        assert all(m.value is None and m.citation_label is None for m in result.metrics)


@pytest.mark.parametrize("question,phrase", [
    ("Which video has the better watch-through rate?", "no measurements"),
    ("What retention improvement resulted from the hook?", "no measurements"),
    ("Which hook caused higher views?", "causal effect"),
    ("How can I improve it?", "Which video do you mean"),
    ("How can I improve this?", "Which video do you mean"),
    ("Is Content 1's transcript available?", "Content 1 transcript evidence status"),
])
def test_limited_requests_skip_vector_execution(current, question, phrase):
    context = context_builder.build_rag_context("p", question)
    result = context_builder.build_direct_answer_if_possible("p", question, context)
    assert not current and phrase in result["answer"]


@pytest.mark.parametrize("question,canonical_slot,analytical_slot,kind", [
    ("Summarize Content 1 and list its views", {"content_1"}, "content_1", "metric"),
    ("Which video has more views, and explain Content 2's opening?", {"content_1", "content_2"}, "content_2", "metric_comparison"),
    ("Which video has more likes, and explain Content 2's opening", {"content_1", "content_2"}, "content_2", "metric_comparison"),
    ("Compare both openings and show their view counts", {"content_1", "content_2"}, None, "metric"),
    ("Explain Content 2's message and suggest an improvement", {"content_2"}, "content_2", "suggest"),
])
def test_mixed_request_retains_each_operation(current, question, canonical_slot, analytical_slot, kind):
    context = context_builder.build_rag_context("p", question)
    plan = context._request_plan
    canonical = next(op for op in plan.operations if not op.retrieves)
    assert canonical.action == kind and set(canonical.slots) == canonical_slot
    assert len(current) == (2 if kind == "suggest" else 1) and current[0].slot == analytical_slot
    assert current[0].query == plan.analytical.text
    assert all(c.slot == analytical_slot for c in context.citations if c.source_type != "metadata") if analytical_slot else True
    base = intelligence_context.canonical_answer(context.intelligence, question, context.intent, context.citations, request=plan)
    fallback = parse_structured_output(
        "invalid json", base.answer_type, canonical_context=context.intelligence, citations=context.citations,
        question=question, intent=context.intent, resolved_request=plan,
    )
    assert fallback.used_fallback
    assert fallback.answer.facts == base.facts
    assert {item.citation_label for item in base.evidence} <= {item.citation_label for item in fallback.answer.evidence}
    assert set(base.limitations) <= set(fallback.answer.limitations)
    if plan.analytical.comparative and plan.analytical.intent == "hook_analysis":
        rendered = render_structured_answer(fallback.answer)
        assert "does not establish which hook is better" in rendered
        assert "Content 1 — verified opening speech" in rendered and "Content 2 — verified opening speech" in rendered
    else:
        assert any("Could not verify an answer to part" in note for note in fallback.answer.limitations)
    if kind == "metric":
        assert {m.slot for fact in base.facts for m in fact.metrics} == canonical_slot
    elif kind == "metric_comparison":
        assert base.facts[0].winner == ("content_2" if "views" in question else "insufficient_evidence")
        assert base.facts[0].objective == ("reach" if "views" in question else "likes")
    else:
        assert all(section.kind == "observation" for section in fallback.answer.sections)


def test_recommendations_use_scoped_evidence(current):
    question = "How can I improve Content 1?"
    context = context_builder.build_rag_context("p", question)
    assert context_builder.build_direct_answer_if_possible("p", question, context) is None
    assert [query.slot for query in current] == ["content_1"]
    assert {c.slot for c in context.citations} == {"content_1"}
    assert resolve_request("Could you rewrite the opening of the first video?").primary.action == "rewrite"


@pytest.mark.parametrize("question,expected_calls", [
    ("What is Content 2's like count?", 0),
    ("Which video has the better watch-through rate?", 0),
    ("How much higher was the like rate because of Content 1's hook?", 0),
    ("What was Content 1's like rate due to its opening?", 0),
    ("Show Content 1's like rate and how many likes did its introduction generate?", 0),
    ("Which video has more views, and explain Content 2's opening?", 1),
])
def test_sse_invocation_and_prompt_scope(monkeypatch, current, question, expected_calls):
    from tests.integration.test_canonical_assistant_stream import decode

    invocations = []
    admissions = []
    monkeypatch.setattr(provider_admission, "admit_current", lambda *_: admissions.append(True) or "admitted")
    monkeypatch.setattr(provider_admission, "check_input", lambda *_: None)
    monkeypatch.setattr(provider_admission, "finish", lambda *_, **__: None)
    monkeypatch.setattr(chat_service, "create_or_get_session", lambda **_: ChatSession(
        session_id="session", project_id="p", created_at="now", updated_at="now",
    ))
    monkeypatch.setattr(chat_service, "add_message", lambda **kwargs: ChatMessage(
        message_id="message", session_id="session", project_id="p", role=kwargs["role"],
        content=kwargs["content"], created_at="now",
    ))
    monkeypatch.setattr(chat_service, "get_recent_messages", lambda **_: [])
    monkeypatch.setattr(chat_service, "get_project_runtime_signals", lambda _: SimpleNamespace(
        cache_hit=None, cache_miss=None, transcript_provider=None, transcript_fallback_used=None, embedding_reused=None,
    ))
    for name in ("annotate_operation", "complete_llm_run", "record_cost_event", "save_chat_citations", "fail_llm_run"):
        monkeypatch.setattr(chat_service, name, lambda *_, **__: None)
    monkeypatch.setattr(chat_service, "start_llm_run", lambda **_: "run")

    original_build = context_builder.build_rag_context
    contexts = []
    def build(*args, **kwargs):
        resolved = original_build(*args, **kwargs)
        contexts.append(resolved)
        return resolved

    monkeypatch.setattr(chat_service, "build_rag_context", build)

    async def invoke(messages):
        invocations.append(messages)
        assert "Content 2 / youtube / opening" in messages[-1].content
        assert "Content 1 / youtube / opening" not in messages[-1].content
        assert "verified_facts_rendered_by_server" in messages[-1].content
        context = contexts[-1]
        base = intelligence_context.canonical_answer(
            context.intelligence, question, context.intent, context.citations, request=context._request_plan,
        )
        opening = next(e for e in context.citations if e.slot == "content_2" and e.source_type == "opening")
        wrong_scope = next(e for e in base.evidence if e.slot == "content_1")
        payload = {"sections": [
            {"operation": 2, "kind": "observation", "text": opening.text, "citation_labels": [opening.citation_label]},
            {"operation": 2, "kind": "interpretation", "text": "Content 1 source wording must be withheld here.",
             "anchor": opening.text, "citation_labels": [wrong_scope.citation_label]},
        ]}
        return SimpleNamespace(content=json.dumps(payload), usage_metadata={})

    monkeypatch.setattr(chat_service, "get_llm", lambda **_: fake_native_llm(invoke))
    async def collect():
        return [decode(event) async for event in chat_service.stream_chat_answer("p", ChatStreamRequest(message=question))]

    events = asyncio.run(collect())
    assert not any(event == "error" for event, _ in events)
    answer = next(data["answer"] for event, data in events if event == "structured_answer")
    assert len(invocations) == len(admissions) == expected_calls
    if expected_calls:
        assert answer["facts"][0]["winner"] == "content_2"
        assert len(answer["sections"]) == 1 and "dopamine" in answer["sections"][0]["text"]
        assert [request.slot for request in current] == ["content_2"]
    else:
        assert not current
        if "hook?" in question or "due to" in question:
            assert "causal contribution" in answer["summary"] and not answer["metrics"]
        if "introduction generate" in question:
            assert [(row["slot"], row["value"]) for row in answer["metrics"]] == [("content_1", 1.0)]
            assert any("causal contribution" in note for note in answer["limitations"])


@pytest.mark.parametrize("question,action", [
    ("Did the opening cause higher engagement for Content 2?", "limit"),
    ("What percentage increase resulted from changing Content 2's opening?", "limit"),
    ("How many extra likes would a shorter opening bring Content 2?", "limit"),
    ("What should I test to improve Content 2's opening?", "recommend"),
    ("What does Content 2 say about why hooks increase engagement?", "source"),
])
def test_distinguish_attribution_forecast_and_source_topic(question, action):
    operation = resolve_request(question).primary
    assert operation.action == action and operation.slots == ("content_2",)


@pytest.mark.parametrize("question,slot,source", [
    ("Now switch to the second video. What does it recommend?", "content_2", None),
    ("Let's look at Content 1 instead. What is its main message?", "content_1", None),
    ("Use Content 2 from now on. Explain its description.", "content_2", "description"),
    ("Focus on the first video. What does it say in the transcript?", "content_1", "transcript"),
])
def test_switch_directive_uses_one_scoped_source_operation(current, question, slot, source):
    context = context_builder.build_rag_context("p", question)
    plan = context._request_plan
    assert plan.analytical.action == "source" and len(plan.operations) == 1
    assert plan.analytical.slots == (slot,)
    assert [(call.slot, call.source_type) for call in current] == [(slot, source)]
    assert all(c.slot == slot and (not source or c.source_type in {source, "metadata"}) for c in context.citations)


def test_switch_does_not_override_conflicting_explicit_scope(current):
    context = context_builder.build_rag_context("p", "Switch to Content 2. Summarize Content 1's transcript.")
    assert "Which video do you mean" in context._request_plan.primary.limitation
    assert not current


def test_observed_rate_gap_preserves_unknowns(current):
    question = "By how many percentage points is Content 1's like rate higher than Content 2's?"
    context = context_builder.build_rag_context("p", question)
    answer = context_builder.build_direct_answer_if_possible("p", question, context)["structured_answer"]
    assert not current
    assert answer.canonical_decision["values"] == {"content_1": 1.0, "content_2": None}
    assert answer.canonical_decision["difference"] is None
    assert all("observed gap" not in reason for reason in answer.key_reasons)


def test_evidence_panel_does_not_adopt_assistant_execution_routes():
    from app.rag.retrieval_service import _evidence_search_mode
    from app.schemas.retrieval import RetrievalMode

    assert _evidence_search_mode("How many likes does it have?") == RetrievalMode.METRIC_DIRECT
    assert _evidence_search_mode("What small decision does Content 2 suggest making today?") == RetrievalMode.STRATEGY_RECOMMENDATION
    assert resolve_request("What small decision does Content 2 suggest making today?").primary.action == "source"

def test_explicit_source_type_is_passed_to_the_retrieval_service(current):
    question = "What does Content 1's description say about dopamine?"
    context = context_builder.build_rag_context("p", question)
    assert {c.source_type for c in context.citations} <= {"description", "metadata"}
    assert len(current) == 1 and current[0].source_type == "description" and current[0].slot == "content_1"

def test_explicit_rewrite_reference_supplies_only_opening_without_retrieving_other_video(current):
    question = "Rewrite Content 1's opening using Content 2"
    context = context_builder.build_rag_context("p", question)
    assert [request.slot for request in current] == ["content_1"]
    assert context._request_plan.analytical.reference == "content_2"
    reference_sources = {c.source_type for c in context.citations if c.slot == "content_2"}
    assert reference_sources == {"opening"}
    base = intelligence_context.canonical_answer(
        context.intelligence, question, context.intent, context.citations, request=context._request_plan,
    )
    assert base.recommendations and all(action.target_slot == "content_1" for action in base.recommendations)

def test_opening_insufficiency_does_not_return_an_unrequested_comparison(current):
    question = "What words does Content 2 use in the opening?"
    context = context_builder.build_rag_context("p", question)
    context.citations = [c for c in context.citations if c.source_type == "metadata"]
    context.intelligence["scoped_evidence_insufficient"] = True
    response = context_builder.build_direct_answer_if_possible("p", question, context)
    assert "No scoped opening observation" in response["answer"] or "not enough source evidence" in response["answer"]
    assert response["structured_answer"].answer_type == "recommendation"

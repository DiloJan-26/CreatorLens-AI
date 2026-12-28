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
    segments = {"content_1": first, "content_2": second}
    monkeypatch.setattr(insight_service, "get_transcript_segments", lambda **kw: deepcopy(segments[kw["slot"]]))
    monkeypatch.setattr(storage_compat_service, "get_rag_chunks", lambda _: [])
    calls = SimpleNamespace(retrieval=[], provider=[], admissions=[], context=[], history=[],
                            project=project, segments=segments, telemetry=[])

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
    monkeypatch.setattr(chat_service, "annotate_operation", lambda *_, **kw: calls.telemetry.append(kw))
    for name in ("complete_llm_run", "fail_llm_run", "save_chat_citations"):
        monkeypatch.setattr(chat_service, name, lambda *_, **__: None)
    monkeypatch.setattr(chat_service, "record_cost_event", lambda *_, **__: True)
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
    ("What is storytelling?", "Storytelling uses a sequence of events to communicate a point or experience."),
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
    assert text == reply
    assert len(calls.provider) == len(calls.admissions) == 1
    assert not calls.retrieval and not answer["evidence"]


def test_effective_thinking_telemetry_includes_reported_count(assistant):
    calls, run = assistant

    def generate(_):
        response = sdk_response(json.dumps({"sections": [
            {"operation": 1, "kind": "background", "text": "A story organizes events into a meaningful sequence."},
        ]}), usage={"input_tokens": 40, "output_tokens": 20, "total_tokens": 67})
        response.usage_metadata.thoughts_token_count = 7
        return response

    _, rendered = run("What is storytelling?", generate)
    assert rendered.startswith("A story organizes events")
    telemetry = calls.telemetry[-1]["telemetry"]["native_generation"]
    assert (telemetry["thinking_level"], telemetry["thinking_tokens"], telemetry["max_output_tokens"]) == (
        "medium", 7, 4096,
    )
    assert len(calls.provider) == len(calls.admissions) == 1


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


def test_dopamine_continuation_and_partial_evidence(assistant):
    calls, run = assistant
    description = "An accessible explanation of dopamine with practical examples and topic-based timecodes."
    opening = "Welcome back to the neuroscience series. Today we explore dopamine pathways."
    from app.models.video import TranscriptSegment
    from app.services.evidence_quality import assess_transcript

    second, _ = evidence(opening, end=5)
    _, quality = assess_transcript([TranscriptSegment.model_validate(s) for s in second], duration=500,
                                   source="fixture", provenance={"caption_track_language": "en"})
    assert quality["status"] == "partial"
    calls.project["content_items"] = [
        item(url="https://www.youtube.com/watch?v=jFw2EqdkzdQ", description=description,
             title="Role of Dopamine in the Brain", creator="Dr. Paulien Moyaert", views=35198, likes=491,
             extraction_status="partial", transcript_evidence={"status": "unavailable"}, duration_seconds=150),
        item("content_2", url="https://www.youtube.com/watch?v=Wa8_nLwQIpg",
             title="2-Minute Neuroscience: Dopamine", creator="Neuroscientifically Challenged", views=1549549, likes=18963,
             description="A technical explanation of receptor pathways.",
             extraction_status="partial", transcript_evidence=quality, duration_seconds=500),
    ]
    calls.segments.update(content_1=[], content_2=second)

    def mock_answer(context):
        plan = context._request_plan
        sections = []
        for i, op in enumerate(plan.operations, 1):
            if op.action == "analysis":
                for slot, sentence in (
                    ("content_1", "Content 1's description uses practical examples to make dopamine approachable. "
                     "The topic-based timecodes also suggest a lesson people can revisit for particular questions."),
                    ("content_2", "Content 2 opens with a returning series introduction to orient the viewer. "
                     "Naming dopamine pathways immediately gives the episode a narrow technical focus."),
                ):
                    relevant = [c for c in context.citations if c.slot == slot and
                                c.citation_label in context.intelligence["operation_evidence"].get(i, [])]
                    preferred = "description" if slot == "content_1" else "opening"
                    selected = next((c for c in relevant if c.source_type == preferred), None)
                    if selected:
                        sections.append(dict(operation=i, kind="interpretation", text=sentence, anchor=selected.text,
                                             citation_labels=[selected.citation_label]))
            if op.action == "suggest":
                sections.extend([
                    dict(operation=i, kind="suggestion",
                         text="Open with a relatable everyday choice before explaining dopamine. Then return to that "
                              "choice after the definition so it forms a narrative thread.",
                         example="Why does the same notification feel impossible to ignore one day and easy to dismiss the next?",
                         citation_labels=[]),
                    dict(operation=i, kind="suggestion",
                         text="Try a visual example alongside the first definition. Show a cue and a choice side by side, "
                              "and revisit the same visual when explaining the mechanism.", citation_labels=[]),
                ])
            if op.comparative and op.intent == "hook_analysis":
                qualifier = next(section for section in sections
                                 if section["operation"] == i and section["text"].startswith("Content 2 opens"))
                qualifier["text"] += " We cannot determine which hook is better."
                sections.append(_section(context, operation=i, slot="content_2",
                                         text="Content 2 has the better hook because its series introduction is stronger."))
        return sdk_response(json.dumps({"sections": sections}))

    messages = [
        "Compare the storytelling approaches of both videos and suggest two practical improvements for Content 1.",
        "Reason it.", "Content 1.", "How can we recreate a better hook?",
        "Is Content 1's hook actually better than Content 2's? Correct me if I am wrong and explain your reasoning.",
    ]
    for i, message in enumerate(messages):
        answer, rendered = run(message, mock_answer)
        plan = calls.context[-1]._request_plan
        assert plan.contextual == (i in {1, 2, 3})
        if i < 2:
            assert "approachable" in rendered and "orient the viewer" in rendered
            assert {row["slot"] for row in answer["evidence"]} == {"content_1", "content_2"}
        if i == 0:
            assert len(rendered.split()) >= 100
            assert "[1]" in rendered and "[2]" in rendered
            prompt = calls.provider[-1][1].content
            assert all(f'"{metric}": {value}' in prompt for metric, value in (
                ("views", 35198), ("likes", 491), ("views", 1549549), ("likes", 18963),
            ))
        if i in {2, 3}:
            assert plan.scoped_slots == ("content_1",)
        if i < 4:
            assert rendered.count("**Content 1:**") == 2
            assert "everyday choice" in rendered and "visual example" in rendered
        if i == 3:
            assert "**Example wording**" in rendered and "same notification feel impossible to ignore" in rendered
            assert all(c["citation_label"] not in rendered for c in answer["evidence"])
        if i == 4:
            assert "better hook because" not in rendered
            assert "We cannot determine which hook is better" in rendered and "description uses practical examples" in rendered
            assert {row["slot"] for row in answer["evidence"]} == {"content_1", "content_2"}
            assert any("Opening speech is unverified for Content 1" in note for note in answer["limitations"])
            assert len(plan.operations) == 1
            assert calls.telemetry[-1]["telemetry"]["native_generation"]["rejection_reasons"]["unverified_hook_ranking"] == 1
        for role, content in (("user", message), ("assistant", rendered)):
            j = len(calls.history)
            calls.history.append(ChatMessage(message_id=f"m{j:02}", session_id="s", project_id="p",
                                            role=role, content=content, created_at=f"2026-12-01T00:00:{j:02}Z"))
    assert len(calls.admissions) == len(calls.provider) == 5


def test_suggestions_cannot_escape_operation_or_target(assistant):
    calls, run = assistant

    def generated(context):
        target = len(context._request_plan.operations)
        return sdk_response(json.dumps({"sections": [
            _section(context, operation=1, slot="content_1", text="Content 1 makes the market reaction tangible."),
            _section(context, operation=1, slot="content_2", kind="suggestion", text="Fireship could open with an example."),
            {"operation": target, "kind": "suggestion", "text": "Try a shorter intro for Content 2.", "citation_labels": []},
            _section(context, operation=1, slot="content_1", text="The narrative is a beachside travel guide."),
            {"operation": target, "kind": "suggestion", "text": "Try an opening that guarantees 20% growth.", "citation_labels": []},
            {"operation": target, "kind": "suggestion", "text": "Try an analogy before the explanation.",
             "example": "Content 2 guarantees 20% growth.", "citation_labels": []},
        ]}))

    _, text = run(STORY, generated)
    assert "Content 1 makes the market reaction tangible" in text and "**Content 1:** Try an analogy" in text
    assert not any(value in text for value in ("shorter intro", "beachside", "20% growth", "Fireship could open"))
    assert calls.telemetry[-1]["telemetry"]["native_generation"]["rejection_reasons"] == {
        "suggestion_wrong_operation": 1, "wrong_content_target": 1, "unsupported_interpretation": 1,
        "unverified_number_or_link": 1, "unsupported_creative_example": 1,
    }

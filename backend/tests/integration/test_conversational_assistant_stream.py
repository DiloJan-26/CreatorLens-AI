
"""Exercise conversational routing with persisted SQL history and the Assistant SSE path."""

import asyncio
from datetime import UTC, datetime, timedelta
from itertools import count
import json
from tests.native_gemini_double import fake_native_llm
from types import SimpleNamespace

from app.db.repositories.chat_repository import ChatRepository
from app.db.repositories.project_repository import ProjectRepository
from app.models.chat import ChatRequest, ChatStreamRequest
from app.rag import chat_service, context_builder, intelligence_context
from app.rag.query_router import REFERENCE_CLARIFICATION
from app.services import chat_memory_service, provider_admission
from tests.integration.test_canonical_assistant_stream import decode
from tests.unit.test_request_routing import current


def test_resumption_reload_scope_switch_and_generation(monkeypatch, db_session, current):
    from app.db.repositories import chat_repository

    # Persisted reference resolution deliberately requires strictly ordered turns.
    # Give the test separate timestamps regardless of Windows clock granularity.
    ticks = count()
    monkeypatch.setattr(chat_repository, "utc_now", lambda: datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=next(ticks)))
    projects = ProjectRepository(db_session)
    for project_id in ("p", "foreign"):
        projects.create(
            project_id=project_id, content_1_url="https://fixture.invalid/1", content_2_url="https://fixture.invalid/2",
            content_1_platform="youtube", content_2_platform="youtube", status="ready",
        )
    ChatRepository(db_session).create_session("p", "s")
    ChatRepository(db_session).create_session("p", "other-session")
    ChatRepository(db_session).create_session("foreign", "foreign-session")
    ChatRepository(db_session).save_message("p", "other-session", "user", "Focus on Content 1.")
    ChatRepository(db_session).save_message("foreign", "foreign-session", "user", "Focus on Content 2.")

    history_reads = []
    invocations = []
    admissions = []
    contexts = []
    monkeypatch.setattr(chat_memory_service, "get_project_record", projects.get)
    monkeypatch.setattr(chat_memory_service, "get_chat_session", lambda **kw: ChatRepository(db_session).get_session(**kw))
    monkeypatch.setattr(chat_memory_service, "create_chat_session", lambda **kw: ChatRepository(db_session).create_session(**kw))
    monkeypatch.setattr(chat_memory_service, "save_chat_message", lambda **kw: ChatRepository(db_session).save_message(**kw))

    def load(**kw):
        rows = ChatRepository(db_session).list_messages(**kw)
        history_reads.append([row["content"] for row in rows])
        return rows

    monkeypatch.setattr(chat_memory_service, "get_chat_messages", load)
    monkeypatch.setattr(chat_service, "save_chat_citations", lambda **kw: ChatRepository(db_session).save_citations(**kw))
    monkeypatch.setattr(chat_service, "get_project_runtime_signals", lambda _: SimpleNamespace(
        cache_hit=None, cache_miss=None, transcript_provider=None, transcript_fallback_used=None, embedding_reused=None,
    ))
    for method in ("annotate_operation", "complete_llm_run", "record_cost_event", "fail_llm_run"):
        monkeypatch.setattr(chat_service, method, lambda *_, **__: None)
    monkeypatch.setattr(chat_service, "start_llm_run", lambda **_: "unit-run")
    monkeypatch.setattr(provider_admission, "admit_current", lambda *_: admissions.append(True) or "fake-admission")
    monkeypatch.setattr(provider_admission, "check_input", lambda *_: None)
    monkeypatch.setattr(provider_admission, "finish", lambda *_, **__: None)

    def build(**kw):
        value = context_builder.build_rag_context(**kw)
        contexts.append(value)
        return value

    monkeypatch.setattr(chat_service, "build_rag_context", build)

    async def invoke(messages):
        invocations.append(messages)
        context = contexts[-1]
        operation = context._request_plan.analytical
        assert operation.text in messages[-1].content
        assert "STALE-REVISION" not in messages[-1].content
        assert "987654321" not in messages[-1].content
        assert {c.slot for c in context.citations} == set(operation.slots)
        assert all(c.evidence_revision != "STALE-REVISION" for c in context.citations)
        answer = intelligence_context.canonical_answer(
            context.intelligence, context._request_plan.effective_question, context.intent,
            context.citations, request=context._request_plan,
        )
        opening = next(item for item in answer.evidence if item.source_type == "opening")
        payload = answer.model_dump(mode="json")
        other_slot = "Content 1" if opening.slot == "content_2" else "Content 2"
        payload["explanation"] = [
            {
                "text": "The inspected passage says " + json.dumps(opening.excerpt) + ".",
                "citation_labels": [opening.citation_label],
            },
            {
                "text": f"{other_slot} proves the same point.",
                "citation_labels": [f"{other_slot} / youtube / opening / unpresented"],
            },
        ]
        return SimpleNamespace(content=json.dumps(payload), usage_metadata={})

    monkeypatch.setattr(chat_service, "get_llm", lambda **_: fake_native_llm(invoke))

    async def collect(question, session="s"):
        return [
            decode(event) async for event in chat_service.stream_chat_answer(
                "p", ChatStreamRequest(message=question, session_id=session),
            )
        ]

    def answer(question):
        db_session.expire_all()
        events = asyncio.run(collect(question))
        assert not any(name == "error" for name, _ in events)
        assert any(name == "done" for name, _ in events)
        return next(data["answer"] for name, data in events if name == "structured_answer")

    initial = "How many likes does it have?"
    assert answer(initial)["summary"] == REFERENCE_CLARIFICATION
    assert history_reads[-1] == []
    resumed = answer("Content 2.")
    assert contexts[-1]._request_plan.resumed
    assert [(row["slot"], row["value"]) for row in resumed["metrics"]] == [("content_2", None)]
    assert "Content 2." not in history_reads[-1]
    opposite = answer("What about the other one?")
    assert [(row["slot"], row["value"]) for row in opposite["metrics"]] == [("content_1", 100)]
    assert not admissions and not invocations and not current

    ChatRepository(db_session).save_message("p", "s", "assistant", "STALE-REVISION: Content 2 has 987654321 views.")
    new_topic = answer("Explain its opening.")
    assert new_topic["explanation"]
    assert len(admissions) == len(invocations) == 1 and current[-1].slot == "content_1"

    answer("Now summarize Content 2.")
    assert current[-1].slot == "content_2"
    directive = "Switch to the first video. Explain its opening."
    switched = answer(directive)
    assert current[-1].slot == "content_1"
    assert len(contexts[-1]._request_plan.operations) == 1
    assert len(switched["explanation"]) == 1
    assert all(label.startswith("Content 1 ") for label in switched["explanation"][0]["citation_labels"])
    assert len(admissions) == len(invocations) == 2

    answer("Now summarize Content 2.")
    updated = answer("What about its views?")
    assert [(row["slot"], row["value"]) for row in updated["metrics"]] == [("content_2", 20000)]
    assert len(admissions) == len(invocations) == 2

    stored = ChatRepository(db_session).list_messages("p", "s", 100)
    assert [row["content"] for row in stored if row["role"] == "user"] == [
        initial, "Content 2.", "What about the other one?", "Explain its opening.",
        "Now summarize Content 2.", directive, "Now summarize Content 2.", "What about its views?",
    ]
    forbidden = asyncio.run(collect("What about its views?", session="foreign-session"))
    assert any(name == "error" for name, _ in forbidden)
    assert len(admissions) == 2

    from app.api.chat import preview_chat_context_endpoint

    preview = preview_chat_context_endpoint("p", ChatRequest(message="What about its views?", session_id="s"))
    assert preview._request_plan.primary.slots == ("content_2",)
    switched_session = preview_chat_context_endpoint("p", ChatRequest(message="What about its views?", session_id="other-session"))
    assert switched_session._request_plan.primary.slots == ("content_1",)

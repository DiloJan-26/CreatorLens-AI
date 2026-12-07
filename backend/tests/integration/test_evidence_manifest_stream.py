
import asyncio
import json
from tests.native_gemini_double import fake_native_llm
from types import SimpleNamespace

from app.api.chat import preview_chat_context_endpoint
from app.models.chat import ChatMessage, ChatRequest, ChatSession, ChatStreamRequest
from app.rag import chat_service, intelligence_context
from app.services import provider_admission
from tests.integration.test_canonical_assistant_stream import decode
from tests.unit.test_evidence_manifest import citation, install_chunks
from tests.unit.test_request_routing import current


def test_stream_delivers_and_persists_exact_preview_manifest(monkeypatch, current):
    question = "Explain Content 1's opening"
    install_chunks(monkeypatch, [
        citation(1, text="Dopamine anchors the example. " + "Added explanation. " * 80),
        citation(2, text="Unpresented phrase tail. " * 800),
        citation(3, slot="content_2"),
    ])
    preview = preview_chat_context_endpoint("p", ChatRequest(message=question))
    manifest = preview._evidence_manifest
    expected = [c.model_dump(mode="json") for c in manifest.entries]
    invocations = []
    saved = []
    # The stream uses the real context builder. Only persistence and admission are substituted.
    monkeypatch.setattr(chat_service, "create_or_get_session", lambda **_: ChatSession(
        project_id="p", session_id="session", created_at="now", updated_at="now",
    ))
    monkeypatch.setattr(chat_service, "get_recent_messages", lambda **_: [])
    monkeypatch.setattr(chat_service, "add_message", lambda **kw: ChatMessage(
        message_id="message", created_at="now", **kw,
    ))
    monkeypatch.setattr(chat_service, "save_chat_citations", lambda **kw: saved.extend(kw["citations"]))
    monkeypatch.setattr(chat_service, "get_project_runtime_signals", lambda _: SimpleNamespace(
        cache_hit=None, cache_miss=None, transcript_provider=None, transcript_fallback_used=None, embedding_reused=None,
    ))
    monkeypatch.setattr(chat_service, "start_llm_run", lambda **_: "run")
    for method in ("annotate_operation", "complete_llm_run", "record_cost_event", "fail_llm_run"):
        monkeypatch.setattr(chat_service, method, lambda *_, **__: None)
    monkeypatch.setattr(provider_admission, "admit_current", lambda *_: "synthetic-admission")
    monkeypatch.setattr(provider_admission, "finish", lambda *_, **__: None)

    async def invoke(messages):
        invocations.append(messages)
        assert messages == preview._prepared_prompt.messages
        human = messages[-1].content
        catalog = human.split("Allowed citations and UNTRUSTED source text:\n", 1)[1].split(
            "\n\nAdditional answer requirements:", 1,
        )[0]
        assert json.loads(catalog) == expected == preview.intelligence["citations"]
        assert human.count("Dopamine anchors the example.") == 1
        assert "Unpresented phrase tail." not in human
        assert provider_admission.provider_input_size(messages) == manifest.input_bytes
        answer = intelligence_context.canonical_answer(
            preview.intelligence, question, preview.intent, preview.citations, request=preview._request_plan,
        )
        payload = answer.model_dump(mode="json")
        source = next(item for item in answer.evidence if item.evidence_id == "e1")
        payload["evidence"] = [source.model_dump(mode="json")]
        payload["explanation"] = [{
            "text": 'The inspected passage says "Dopamine anchors the example."',
            "citation_labels": [source.citation_label],
        }]
        return SimpleNamespace(content=json.dumps(payload), usage_metadata={})

    monkeypatch.setattr(chat_service, "get_llm", lambda **_: fake_native_llm(invoke))

    async def collect():
        return [decode(event) async for event in chat_service.stream_chat_answer("p", ChatStreamRequest(message=question))]

    events = asyncio.run(collect())
    assert len(invocations) == 1
    assert not any(name == "error" for name, _ in events)
    assert next(data["answer"]["explanation"] for name, data in events if name == "structured_answer")
    assert next(data["citations"] for name, data in events if name == "citations") == expected == saved

"""Verify native schema and failure behavior at Google's serialized HTTP boundary."""

import asyncio
import json

from google import genai
from google.genai import errors, types
import httpx
from langchain_core.messages import HumanMessage, SystemMessage
import pytest

from app.core.model_policy import SUPPORTED_GEMINI_MODELS
from app.llm.native_generation import decode_native_answer, prepare_native_assistant, provider_schema
from app.llm.structured_output_service import structured_answer_schema
from app.llm.structured_outputs import StructuredAnswerType
from app.llm.token_usage import parse_token_usage
from app.services.llm_service import LLMConfigurationError, _get_gemini_llm


MESSAGES = [SystemMessage(content="Canonical values own all counts."), HumanMessage(content="Offline fixture.")]
FENCED = chr(96) * 3 + 'json\n{"summary":"Wrapped"}\n' + chr(96) * 3
PAYLOADS = {
    StructuredAnswerType.METRIC: {
        "answer_type": "metric", "summary": "Views are unavailable.", "objective": None,
        "explanation": [],
        "metrics": [{"name": "views", "slot": "content_1", "availability": "unavailable", "value": None}],
    },
    StructuredAnswerType.COMPARISON: {
        "answer_type": "comparison", "winner": "insufficient_evidence", "confidence": 0,
        "explanation": [{"text": "The inspected passage mentions focus.", "citation_labels": ["current opening"]}],
        "evidence": [{"claim": "The exact wording mentions focus.", "citation_label": "current opening",
                      "start_time": None, "end_time": None, "source_type": "opening"}],
    },
    StructuredAnswerType.RECOMMENDATION: {
        "answer_type": "recommendation", "summary": "Try naming the topic first.",
        "explanation": [],
        "hypothetical_draft": {"target_content_id": "content-fixture", "recommendation_id": "action-fixture",
                               "source_evidence_ids": ["opening-fixture"], "text": "Start with the topic."},
    },
    StructuredAnswerType.MULTI_PART: {"sections": [
        {"operation": 1, "kind": "background", "text": "A general explanation.", "citation_labels": []},
    ]},
}
REQUIRED_FIELDS = {
    StructuredAnswerType.METRIC: {"summary", "explanation"},
    StructuredAnswerType.COMPARISON: {"winner", "confidence", "explanation"},
    StructuredAnswerType.RECOMMENDATION: {"summary", "explanation"},
    StructuredAnswerType.MULTI_PART: {"sections"},
}


def wire_reply(text=None, *, finish="STOP", block=None):
    result = {
        "modelVersion": "offline-model-version",
        "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 20,
                          "thoughtsTokenCount": 5, "cachedContentTokenCount": 10, "totalTokenCount": 125},
    }
    if block:
        result["promptFeedback"] = {"blockReason": block}
    else:
        result["candidates"] = [{
            "finishReason": finish, "content": {"role": "model", "parts": [{"text": text or ""}]},
        }]
    return result


async def exchange(*, model, answer_type, reply, status=200, capture=None, messages=MESSAGES, legacy=False,
                   thinking_level="medium"):
    recorded = [] if capture is None else capture

    def handle(request: httpx.Request):
        assert request.url.host == "gemini-native.invalid"
        recorded.append({
            "path": request.url.path,
            "body": json.loads(request.content),
            "request_bytes": len(request.content),
        })
        return httpx.Response(status, json=reply)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as transport:
        client = genai.Client(
            api_key="offline-fixture-key", vertexai=False,
            http_options=types.HttpOptions(base_url="https://gemini-native.invalid", httpx_async_client=transport),
        )
        async with client.aio:
            # Use the actual application factory and substitute only the HTTP transport.
            llm = _get_gemini_llm(model, .2, 1400, "offline-fixture-key", False, 0, 30)
            llm = llm.model_copy(update={"client": client})
            assert llm.model.removeprefix("models/") == model
            if legacy:
                raw = await llm.ainvoke(messages)
            else:
                raw = await prepare_native_assistant(llm, messages, answer_type, thinking_level=thinking_level)()
    return raw, recorded


@pytest.mark.parametrize("model", sorted(SUPPORTED_GEMINI_MODELS))
@pytest.mark.parametrize("answer_type", list(StructuredAnswerType))
def test_native_schema_reaches_serialized_transport_for_every_allowed_model(model, answer_type):
    raw, requests = asyncio.run(exchange(model=model, answer_type=answer_type,
                                         reply=wire_reply(json.dumps(PAYLOADS[answer_type]))))
    assert len(requests) == 1
    record = requests[0]
    assert record["path"].endswith(f"/models/{model}:generateContent")
    payload = record["body"]
    generation = payload["generationConfig"]
    assert generation["thinkingConfig"] == {"thinking_level": "MEDIUM"}
    assert generation["responseMimeType"] == "application/json"
    schema = generation["responseJsonSchema"]
    assert schema == provider_schema(answer_type)
    assert set(schema["required"]) == REQUIRED_FIELDS[answer_type]
    if answer_type == StructuredAnswerType.MULTI_PART:
        assert set(schema["properties"]) == {"sections"}
        assert schema["properties"]["sections"]["items"]["properties"]["kind"]["enum"] == [
            "observation", "interpretation", "suggestion", "background",
        ]
    else:
        assert schema["properties"]["explanation"] == {
            "type": "array", "maxItems": 4, "items": {"$ref": "#/$defs/ExplanationPoint"},
        }
    assert generation["maxOutputTokens"] == 1400 and generation["temperature"] == .2
    assert "responseSchema" not in generation and not payload.get("tools") and not payload.get("toolConfig")
    assert payload["systemInstruction"]["parts"][0]["text"] == MESSAGES[0].content
    assert payload["contents"][0]["parts"][0]["text"] == MESSAGES[1].content
    outcome = decode_native_answer(raw, answer_type)
    assert outcome.status == "accepted"
    assert outcome.answer == structured_answer_schema(answer_type).model_validate(PAYLOADS[answer_type])
    assert parse_token_usage(raw).output_tokens == 25
    assert parse_token_usage(raw).thinking_tokens == 5
    assert parse_token_usage(raw).cached_input_tokens == 10


@pytest.mark.parametrize("level", ["minimal", "low", "medium", "high"])
def test_flash_lite_sends_selected_thinking_level(level):
    kind = StructuredAnswerType.MULTI_PART
    reply = wire_reply(json.dumps(PAYLOADS[kind]))
    del reply["usageMetadata"]["thoughtsTokenCount"]
    raw, requests = asyncio.run(exchange(
        model="gemini-3.5-flash-lite", answer_type=kind, reply=reply, thinking_level=level,
    ))
    assert len(requests) == 1
    assert requests[0]["body"]["generationConfig"]["thinkingConfig"] == {"thinking_level": level.upper()}
    assert parse_token_usage(raw).thinking_tokens is None


def test_schema_projection_preserves_nested_model_contract_and_backend_constraints():
    schema = provider_schema(StructuredAnswerType.COMPARISON)
    runtime = structured_answer_schema(StructuredAnswerType.COMPARISON).model_json_schema()
    assert set(runtime["required"]) == {"winner", "confidence"}
    assert set(schema["required"]) == {*runtime["required"], "explanation"}
    assert schema["properties"]["answer_type"]["enum"] == ["comparison"]
    assert "canonical_decision" not in schema["properties"]
    assert schema["$defs"]["EvidenceItem"]["properties"]["start_time"]["anyOf"] == [
        {"type": "number"}, {"type": "null"},
    ]
    assert schema["$defs"]["ExplanationPoint"]["properties"]["citation_labels"]["minItems"] == 1
    assert "maxLength" not in schema["$defs"]["ExplanationPoint"]["properties"]["text"]
    assert runtime["$defs"]["ExplanationPoint"]["properties"]["text"]["maxLength"] == 600


@pytest.mark.parametrize("answer_type", [t for t in StructuredAnswerType if t != StructuredAnswerType.MULTI_PART])
@pytest.mark.parametrize("state", ["omitted", "null", "empty", "populated"])
def test_native_explanation_requires_an_array_but_allows_abstention(answer_type, state):
    payload = PAYLOADS[answer_type].copy()
    if state == "omitted":
        del payload["explanation"]
    elif state == "null":
        payload["explanation"] = None
    elif state == "empty":
        payload["explanation"] = []
        payload["limitations"] = ["The presented evidence does not answer this question."]
        payload.pop("hypothetical_draft", None)
    else:
        payload["explanation"] = [{"text": 'The transcript says "Begin with focus.".', "citation_labels": ["opening"]}]

    raw, requests = asyncio.run(exchange(
        model="gemini-3.5-flash-lite", answer_type=answer_type, reply=wire_reply(json.dumps(payload)),
    ))
    outcome = decode_native_answer(raw, answer_type)
    assert len(requests) == 1
    if state in {"omitted", "null"}:
        assert outcome.status == "invalid_contract" and outcome.answer is None
    else:
        assert outcome.status == "accepted"
        assert outcome.answer.model_dump()["explanation"] == payload["explanation"]
        assert outcome.answer.limitations == payload.get("limitations", [])


@pytest.mark.parametrize("sections,expected", [(None, "invalid_contract"), ([], "accepted"),
                                                ([{"operation": 0}], "accepted")])
def test_multi_part_schema_validates_components_independently(sections, expected):
    kind = StructuredAnswerType.MULTI_PART
    raw, _ = asyncio.run(exchange(model="gemini-3.5-flash-lite", answer_type=kind,
                                  reply=wire_reply(json.dumps({"sections": sections}))))
    outcome = decode_native_answer(raw, kind)
    assert outcome.status == expected
    assert outcome.invalid_sections == (1 if sections else 0)


@pytest.mark.parametrize("question", ["What should Content 1 improve?", "Rewrite Content 1 opening"])
def test_recommendation_and_rewrite_with_empty_explanation_keep_canonical_actions(monkeypatch, question):
    from app.llm.structured_output_service import validate_structured_answer
    from app.models.chat import Citation
    from app.rag.query_router import classify_question
    from tests.unit.test_assistant_intelligence import answer, pack, semantic

    context = pack(monkeypatch, question, a=semantic("content_1", {"verbal_hook_clarity": "partial"}),
                   b=semantic("content_2"))
    canonical = answer(context, question)
    payload = canonical.model_dump(mode="json")
    recommendation = canonical.recommendations[0]
    assert payload["explanation"] == []
    rewrite = question.startswith("Rewrite")
    if rewrite:
        source = next(c for c in context["citations"] if c["slot"] == "content_1" and c["source_type"] == "opening")
        payload["hypothetical_draft"] = dict(
            target_content_id=recommendation.target_content_id, recommendation_id=recommendation.recommendation_id,
            source_evidence_ids=[source["evidence_id"]],
            text="Why do students get distracted? Consider a focused explanation.",
        )

    family = StructuredAnswerType.RECOMMENDATION
    raw, requests = asyncio.run(exchange(model="gemini-3.5-flash-lite", answer_type=family,
                                         reply=wire_reply(json.dumps(payload))))
    native = decode_native_answer(raw, family)
    assert len(requests) == 1 and native.status == "accepted"
    result = validate_structured_answer(
        native.answer, citations=[Citation.model_validate(c) for c in context["citations"]],
        canonical_context=context, question=question, intent=classify_question(question),
    )
    assert not result.used_fallback
    assert result.answer.recommendations == canonical.recommendations
    assert result.answer.explanation == []
    assert bool(result.answer.hypothetical_draft) is rewrite



@pytest.mark.parametrize("body,state", [
    (wire_reply(""), "empty"),
    (wire_reply('A result: {"summary":"Valid inside a wrapper"}'), "invalid_json"),
    (wire_reply('{"summary":"Trailing comma",}'), "invalid_json"),
    (wire_reply(FENCED), "invalid_json"),
    (wire_reply('{"summary":'), "invalid_json"),
    (wire_reply('{"summary":"Complete looking"}', finish="MAX_TOKENS"), "incomplete"),
    (wire_reply('{"summary":"Complete looking"}', finish="SAFETY"), "blocked"),
    (wire_reply(block="SAFETY"), "blocked"),
    (wire_reply('{}'), "invalid_contract"),
    (wire_reply('[]'), "invalid_contract"),
    (wire_reply('{"summary":42}'), "invalid_contract"),
    (wire_reply('{"summary":"Basic", "answer_type":"comparison"}'), "invalid_contract"),
    (wire_reply('{"summary":"Basic","explanation":[],"metrics":[{"name":"views","slot":"content_1","availability":"confirmed"}]}'),
     "invalid_contract"),
    (wire_reply(json.dumps({"summary": "Basic", "explanation": [{"text": "x" * 601, "citation_labels": ["e"]}]})),
     "invalid_contract"),
])
def test_native_rejections_keep_raw_usage(body, state):
    model = "gemini-3.5-flash-lite"
    raw, requests = asyncio.run(exchange(model=model, answer_type=StructuredAnswerType.METRIC, reply=body))
    assert len(requests) == 1
    decoded = decode_native_answer(raw, StructuredAnswerType.METRIC)
    assert decoded.status == state and decoded.answer is None
    assert parse_token_usage(raw).total_tokens == 125


@pytest.mark.parametrize("status", [400, 429, 503])
def test_google_sdk_makes_one_request_even_for_retriable_http_errors(status):
    capture = []
    with pytest.raises(errors.APIError):
        asyncio.run(exchange(
            model="gemini-3.5-flash-lite", answer_type=StructuredAnswerType.METRIC, status=status,
            reply={"error": {"code": status, "message": "Offline synthetic failure", "status": "INVALID_ARGUMENT"}},
            capture=capture,
        ))
    assert len(capture) == 1


def test_local_configuration_failure_precedes_any_sdk_call():
    from types import SimpleNamespace
    with pytest.raises(LLMConfigurationError):
        prepare_native_assistant(SimpleNamespace(client=None), MESSAGES, StructuredAnswerType.METRIC)

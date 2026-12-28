"""Native Gemini constraints for the Assistant, with the raw SDK response intact."""

from dataclasses import dataclass
from functools import lru_cache, partial
import json

from google.genai import types
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import ValidationError

from app.llm.structured_output_service import structured_answer_schema
from app.llm.structured_outputs import AnswerSection, MultiPartAnswer, StructuredAnswer, StructuredAnswerType
from app.services.llm_service import LLMConfigurationError


SCHEMA_VERSION = "assistant-native-2.2.0"
_SCHEMA_ANNOTATIONS = {"title", "default", "minLength", "maxLength"}
_SAFETY_STOPS = {
    "SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "MODEL_ARMOR",
    "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT",
}


def _provider_projection(value):
    if isinstance(value, list):
        return [_provider_projection(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {
        key: ({name: _provider_projection(schema) for name, schema in field.items()}
              if key in {"properties", "$defs"} else _provider_projection(field))
        for key, field in value.items() if key not in _SCHEMA_ANNOTATIONS and key != "const"
    }
    if "const" in value:
        result["enum"] = [value["const"]]
    return result


@lru_cache(maxsize=3)
def provider_schema(answer_type: StructuredAnswerType) -> dict:
    """Project the same application model into Gemini's response-schema subset."""
    if answer_type == StructuredAnswerType.MULTI_PART:
        section = AnswerSection.model_json_schema()
        section["properties"].pop("anchor")
        section["required"].append("citation_labels")
        return _provider_projection({
            "type": "object", "properties": {
                "sections": {"type": "array", "items": section},
            }, "required": ["sections"],
        })
    schema = structured_answer_schema(answer_type).model_json_schema()
    # The backend supplies this decision from the canonical snapshot. Leaving an
    # unconstrained object in the provider schema invites a second decision.
    schema["properties"].pop("canonical_decision", None)
    # Native responses must make the explanation explicit. An empty array
    # permits abstention and drafts whose content lives in their own field.
    required = schema.setdefault("required", [])
    if "explanation" not in required:
        required.append("explanation")
    return _provider_projection(schema)


@lru_cache(maxsize=3)
def provider_schema_bytes(answer_type: StructuredAnswerType) -> int:
    return len(json.dumps(provider_schema(answer_type), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def prepare_native_assistant(llm, messages, answer_type: StructuredAnswerType, *, thinking_level: str = "medium"):
    """Reuse the admitted LangChain client's public SDK transport.

    LangChain 4.2.4 converts a zero-candidate reply into an empty AIMessage
    without its usage. A single SDK call preserves that response for accounting.
    """
    if len(messages) != 2 or not isinstance(messages[0], SystemMessage) or not isinstance(messages[1], HumanMessage):
        raise LLMConfigurationError("The Assistant requires one system instruction and one user message.")
    if not all(isinstance(message.content, str) for message in messages) or llm.client is None:
        raise LLMConfigurationError("The native Assistant provider configuration is unavailable.")
    try:
        config = types.GenerateContentConfig(
            system_instruction=messages[0].content,
            temperature=llm.temperature,
            max_output_tokens=llm.max_output_tokens,
            thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel(thinking_level.upper())),
            candidate_count=1,
            response_mime_type="application/json",
            response_json_schema=provider_schema(answer_type),
            http_options=types.HttpOptions(
                timeout=int(llm.timeout * 1000),
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
    except (TypeError, ValueError):
        raise LLMConfigurationError("The Assistant response schema or provider settings are incompatible.") from None
    return partial(llm.client.aio.models.generate_content, model=llm.model, contents=messages[1].content, config=config)


@dataclass(frozen=True, slots=True)
class NativeDecode:
    status: str
    answer: StructuredAnswer | None = None
    finish_reason: str | None = None
    block_reason: str | None = None
    invalid_sections: int = 0
    provider_output_produced: bool = False
    decoded_components: int | None = None

    def telemetry(self) -> dict:
        return {
            "mode": "gemini_native_json_schema",
            "schema_version": SCHEMA_VERSION,
            "structure": self.status,
            "finish_reason": self.finish_reason,
            "block_reason": self.block_reason,
            "invalid_sections": self.invalid_sections,
            "provider_output_produced": self.provider_output_produced,
            "decoded_components": self.decoded_components,
        }


def _enum_value(enum, value) -> str | None:
    if value is None:
        return None
    try:
        return enum(value).value
    except ValueError:
        return "UNKNOWN"


def decode_native_answer(raw: types.GenerateContentResponse | None, answer_type: StructuredAnswerType) -> NativeDecode:
    if raw is None:
        return NativeDecode("no_response")
    block = _enum_value(types.BlockedReason, raw.prompt_feedback.block_reason if raw.prompt_feedback else None)
    candidates = raw.candidates or []
    finish = _enum_value(types.FinishReason, candidates[0].finish_reason if candidates else None)
    output_produced = any(
        part.text and not part.thought for candidate in candidates if candidate.content
        for part in candidate.content.parts or ()
    )
    metadata = dict(finish_reason=finish, block_reason=block, provider_output_produced=output_produced)
    if (block and block != "BLOCKED_REASON_UNSPECIFIED") or finish in _SAFETY_STOPS:
        return NativeDecode("blocked", **metadata)
    if not candidates:
        return NativeDecode("empty", block_reason=block)
    if finish != "STOP":
        return NativeDecode("incomplete", **metadata)
    if len(candidates) != 1 or raw.function_calls:
        return NativeDecode("unexpected_response", **metadata)
    # The SDK decodes response_json_schema responses with json.loads on the
    # entire text. A missing parsed value is never repaired from a substring.
    if raw.parsed is None:
        status = "invalid_json" if (raw.text or "").strip() else "empty"
        return NativeDecode(status, **metadata)
    if answer_type == StructuredAnswerType.MULTI_PART:
        if not isinstance(raw.parsed, dict) or not isinstance(raw.parsed.get("sections"), list):
            return NativeDecode("invalid_contract", **metadata)
        sections = []
        rejected = 0
        for item in raw.parsed["sections"]:
            try:
                sections.append(AnswerSection.model_validate(item, strict=True))
            except ValidationError:
                rejected += 1
        return NativeDecode("accepted", MultiPartAnswer(sections=sections), invalid_sections=rejected,
                            decoded_components=len(sections), **metadata)
    if not isinstance(raw.parsed, dict) or "explanation" not in raw.parsed:
        return NativeDecode("invalid_contract", **metadata)
    try:
        answer = structured_answer_schema(answer_type).model_validate(raw.parsed)
    except ValidationError:
        return NativeDecode("invalid_contract", **metadata)
    return NativeDecode("accepted", answer=answer, decoded_components=len(answer.explanation), **metadata)

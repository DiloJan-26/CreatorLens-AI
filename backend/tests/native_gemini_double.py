"""Controlled Assistant SDK boundary for orchestration tests."""

import json
from types import SimpleNamespace

from google.genai import types
from langchain_core.messages import HumanMessage, SystemMessage


def sdk_response(content, usage=None, *, finish="STOP"):
    usage = usage or {}
    try:
        payload = json.loads(content)
    except json.JSONDecodeError:
        payload = None
    response = types.GenerateContentResponse(
        candidates=[types.Candidate(
            finish_reason=finish, content=types.Content(parts=[types.Part(text=content)]),
        )],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=usage.get("input_tokens"),
            candidates_token_count=usage.get("output_tokens"),
            total_token_count=usage.get("total_tokens"),
        ),
        model_version="gemini-3.5-flash-lite",
    )
    response.parsed = payload
    return response


def fake_native_llm(callback):
    async def generate_content(*, model, contents, config):
        assert model == "gemini-3.5-flash-lite"
        assert config.response_mime_type == "application/json" and config.response_json_schema["type"] == "object"
        assert config.http_options.retry_options.attempts == 1
        assert config.automatic_function_calling.disable is True
        response = await callback([SystemMessage(content=config.system_instruction), HumanMessage(content=contents)])
        if isinstance(response, types.GenerateContentResponse):
            return response
        return sdk_response(response.content, response.usage_metadata)

    return SimpleNamespace(
        client=SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))),
        model="gemini-3.5-flash-lite",
        temperature=0.2,
        max_output_tokens=4096,
        timeout=30,
    )

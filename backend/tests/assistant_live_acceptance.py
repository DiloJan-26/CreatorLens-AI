"""Owner-run Gemini acceptance against synthetic evidence. Never collected by pytest."""

import argparse
from getpass import GetPassWarning, getpass
import json
import os
import warnings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Make at most two paid calls with a test key")
    args = parser.parse_args()
    print("Synthetic fixtures only. Maximum 2 Gemini calls. Configured estimate ceiling: USD 0.031 per call, USD 0.062 total.")
    if not args.execute:
        print("Dry run. Review the cost and rerun with --execute only if you approve.")
        return 0
    if input("Type ACCEPT 2 to approve both calls: ") != "ACCEPT 2":
        return 1
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        key = getpass("Non-production Gemini API key: ").strip()
    if not key:
        return 1

    from app.core.config import Settings

    Settings.model_config["env_file"] = None
    aliases = {field.alias for field in Settings.model_fields.values()}
    for name in list(os.environ):
        if name in aliases or name.startswith(("GOOGLE_", "GEMINI_", "LANGSMITH_", "LANGCHAIN_", "OTEL_")):
            os.environ.pop(name, None)
    os.environ.update(ENVIRONMENT="test", LANGSMITH_TRACING="false")

    import pytest

    from app.llm.native_generation import prepare_native_assistant
    from app.models.chat import ChatMessage
    from app.services.llm_service import _get_gemini_llm
    from app.services.provider_admission import paid_configuration, provider_input_size
    from tests.integration.test_multi_part_assistant import DOPAMINE_HOOK, DOPAMINE_STORY, assistant, dopamine_sources

    settings = Settings(
        _env_file=None, LLM_MODEL="gemini-3.5-flash-lite", ASSISTANT_THINKING_LEVEL="medium",
        ASSISTANT_MAX_OUTPUT_TOKENS=4096, PROVIDER_EMERGENCY_STOP=False, GEMINI_API_KEY=key,
        PROVIDER_OPERATION_CEILING_USD="0.031",
    )
    paid_configuration(settings, "assistant")
    llm = _get_gemini_llm(settings.llm_model, settings.llm_temperature, settings.assistant_max_output_tokens,
                          key, False, 0, settings.llm_timeout_seconds)
    attempts = 0

    async def provider(messages, context):
        nonlocal attempts
        if attempts >= 2 or provider_input_size(messages) > settings.provider_input_byte_limit:
            raise RuntimeError("The acceptance budget would be exceeded.")
        invoke = prepare_native_assistant(llm, messages, context._prepared_prompt.prompt.answer_type,
                                          thinking_level=settings.assistant_thinking_level)
        attempts += 1
        response = await invoke()
        text = "".join(part.text for candidate in response.candidates or () if candidate.content
                       for part in candidate.content.parts or () if part.text and not part.thought)
        print("\n--- Gemini candidate (synthetic fixture) ---\n", text or "(no candidate text)")
        return response

    with pytest.MonkeyPatch.context() as patch:
        calls, run = assistant.__wrapped__(patch)
        dopamine_sources(calls)
        for question in (DOPAMINE_STORY, DOPAMINE_HOOK):
            print("\nQuestion:", question)
            _, rendered = run(question, provider=provider)
            print("\n--- Validated and rendered ---\n", rendered)
            telemetry = calls.telemetry[-1]["telemetry"]
            print("\n--- Redacted stages ---\n", json.dumps({
                "routing": calls.context[-1].intelligence["answer_routing"],
                "generation": telemetry.get("native_generation"),
            }, indent=2))
            for role, content in (("user", question), ("assistant", rendered)):
                calls.history.append(ChatMessage(
                    message_id=str(len(calls.history)), session_id="s", project_id="p",
                    role=role, content=content, created_at="2026-12-01T00:00:00Z",
                ))
    print(f"Provider calls attempted: {attempts}. Review both answers against the acceptance gates.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

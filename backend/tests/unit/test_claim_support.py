"""Regression controls for claim support against the finalized source catalog."""

import pytest

from app.llm.grounded_claims import supported_bound_metric
from app.llm.source_claims import source_supports
from app.llm.structured_output_service import validate_structured_answer
from app.rag import context_builder, intelligence_context
from tests.unit.test_evidence_manifest import citation, install_chunks
from tests.unit.test_request_routing import current


@pytest.mark.parametrize(("source_text", "claim", "expected"), [
    ("Try studying for 25 minutes.", 'The transcript says "Try studying for 25 minutes."', True),
    ("Try studying for 25 minutes.", 'The transcript says "Try studying for 35 minutes."', False),
    ("Try studying for 25 minutes.", "The creator recommends studying for 25 minutes.", True),
    ("Try studying for 25 minutes.", "The creator recommends studying for 25 hours.", False),
    ("The creator does not recommend skipping sleep.", "The creator does not recommend skipping sleep.", True),
    ("The creator does not recommend skipping sleep.", "The creator recommends skipping sleep.", False),
    ("The creator does not recommend skipping sleep.", 'The transcript says "recommend skipping sleep."', False),
    ("Turn off your phone alerts before studying.", "The passage advises pausing notifications.", True),
    ("Turn off your phone alerts before studying.", "The passage advises silencing alarms.", False),
    ("Try studying for 25 minutes.", 'The transcript says "Try studying for 25 minutes." This guarantees better grades.', False),
    ("Try studying for 25 minutes.", 'The description says "Try studying for 25 minutes."', False),
    ("Try studying for 25 minutes.", 'Content 2 says "Try studying for 25 minutes."', False),
    ("Try studying for 25 minutes.", "Studying for 25 minutes led to more sustained attention.", False),
])
def test_source_statement_requires_the_right_proposition(source_text, claim, expected):
    assert source_supports(claim, [citation(1, text=source_text)], "Summarize Content 1", {"content_1"}) == expected


def test_comparative_synthesis_binds_each_clause_to_the_correct_video():
    a = citation(1, text="The desk should be clear.")
    b = citation(2, slot="content_2", text="The phone should be away.")
    identical = citation(3, slot="content_2", text=a.text)
    question = "Compare advice in both videos."
    slots = {"content_1", "content_2"}
    assert source_supports("Content 1 says the desk should be clear, while Content 2 says the phone should be away.",
                           [a, b], question, slots)
    assert not source_supports("Content 1 says the phone should be away, while Content 2 says the desk should be clear.",
                               [a, b], question, slots)
    assert source_supports("Content 1 says the desk should be clear, while Content 2 says the desk should be clear.",
                           [a, identical], question, slots)
    assert not source_supports("Content 1 says the desk should be clear, while Content 2 says the desk should be clear.",
                               [a], question, slots)


@pytest.mark.parametrize(("question", "source_text", "claim", "expected"), [
    ("What is the name of the sponsoring company in Content 1?", "The sponsor is mentioned later.",
     'The transcript says "The sponsor is mentioned later."', False),
    ("What is the name of the sponsoring company in Content 1?", "This video is sponsored by Northstar.",
     'The transcript says "This video is sponsored by Northstar."', True),
    ("What VAT rate does Content 1 recommend?", "Use a 20% VAT rate in this example.",
     'The transcript says "Use a 20% VAT rate in this example."', True),
    ("What VAT rate does Content 1 recommend?", "Finish 20% of the lesson today.",
     'The transcript says "Finish 20% of the lesson today."', False),
])
def test_context_cannot_substitute_for_the_requested_fact(question, source_text, claim, expected):
    assert source_supports(claim, [citation(1, text=source_text)], question, {"content_1"}) == expected


def test_partial_content_support_keeps_the_other_slot_explicit(monkeypatch, current):
    question = "Compare the advice in both transcripts."
    proof = "The desk should be clear."
    install_chunks(monkeypatch, [
        citation(1, text=proof),
        citation(2, slot="content_2", text="I start my timer after lunch."),
    ])
    ctx = context_builder.build_rag_context("p", question)
    base = intelligence_context.canonical_answer(ctx.intelligence, question, ctx.intent, ctx.citations,
                                                 request=ctx._request_plan)
    payload = base.model_dump(mode="json")
    source = next(item for item in base.evidence if item.evidence_id == "e1")
    payload["explanation"] = [{"text": f'Content 1 says "{proof}"', "citation_labels": [source.citation_label]}]
    result = validate_structured_answer(type(base).model_validate(payload), canonical_context=ctx.intelligence,
                                       citations=ctx.citations, question=question, intent=ctx.intent,
                                       resolved_request=ctx._request_plan)
    assert result.grounding_outcome == "partial" and not result.used_fallback
    assert len(result.answer.explanation) == 1
    assert any("did not verify" in note and "Content 2" in note for note in result.answer.limitations)


@pytest.mark.parametrize(("available", "expected"), [
    (True, "has transcript evidence, but no supporting passage was presented"),
    (False, "No usable transcript was available"),
])
def test_direct_insufficiency_preserves_source_availability(monkeypatch, current, available, expected):
    question = "What does Content 1's transcript say about taxes?"
    install_chunks(monkeypatch, [])
    ctx = context_builder.build_rag_context("p", question)
    ctx.intelligence["scoped_evidence_insufficient"] = True
    ctx.intelligence["content_evidence"]["content_1"]["quality"] = {"status": "valid" if available else "unavailable"}
    reply = context_builder.build_direct_answer_if_possible("p", question, ctx)
    assert expected in reply["answer"]


def test_topic_after_greeting_requires_both_named_terms_and_source_order():
    claim = "The inspected passage introduces dopamine and sleep after a greeting."
    def supported(passage):
        return source_supports(claim, [citation(1, text=passage)], "Summarize Content 1.", {"content_1"})
    assert supported("Hello everyone. Today we discuss dopamine and sleep.")
    assert not supported("Today we discuss dopamine and sleep. Hello everyone.")
    assert not supported("Hello everyone. Today we discuss dopamine. Sleep happens later.")
    assert not supported("Hello everyone. I won't discuss dopamine and sleep.")


def test_current_metric_requires_correct_units_and_own_metadata(current):
    question = "What is Content 1's like rate?"
    ctx = context_builder.build_rag_context("p", question)
    metadata = [source for source in ctx.citations if source.source_type == "metadata"]
    assert supported_bound_metric("Content 1 has a like rate of 1.0%.", ctx.intelligence, metadata)
    assert not supported_bound_metric("Content 1 has a like rate of 1.0 percentage points.", ctx.intelligence, metadata)
    assert not supported_bound_metric("Content 2 has a like rate of 1.0%.", ctx.intelligence, metadata)
    assert not supported_bound_metric("Content 1 has a like rate of 1.0%.", ctx.intelligence, [])

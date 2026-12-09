import pytest

from app.models.chat import ChatMessage
from app.rag.conversation_resolution import resolve_conversational_request
from app.rag.query_router import bind_descriptive_targets, resolve_request
from app.rag.context_builder import _first_spoken_citation


@pytest.mark.parametrize("question,slots,source,fallback,first_line", [
    ("Use Content 2's transcript. What does the speaker advise?", ("content_2",), "transcript", False, False),
    ("Now for Content 1 only, what does it tell us to try?", ("content_1",), None, False, False),
    ("What can the sensor detect, and why is that useful?", ("content_1", "content_2"), None, False, False),
    ("Compare both videos using the description if transcripts are unavailable.", ("content_1", "content_2"), None, True, False),
    ("Compare the first spoken sentences of both videos and tell me if you only have one.",
     ("content_1", "content_2"), None, False, True),
])
def test_related_instructions_keep_one_analytical_operation(question, slots, source, fallback, first_line):
    request = resolve_request(question)
    assert len(request.operations) == 1
    op = request.analytical
    assert op is not None and op.slots == slots
    assert (op.source_type, op.description_fallback, op.first_spoken_line) == (source, fallback, first_line)


def test_discourse_marker_cannot_override_the_anchor():
    previous = ChatMessage(project_id="p", session_id="s", message_id="a", role="user",
                           content="What does Content 2 explain about night trains?", created_at="2026-11-01T00:00:00Z")
    request = resolve_conversational_request("Okay, what does the other video say about stations?", [previous])
    assert request.analytical.slots == ("content_1",)
    assert "stations" in request.analytical.text
    assert "night trains" not in request.analytical.text


def test_descriptive_metric_reference_uses_current_sources_and_ambiguity_is_safe():
    question = resolve_request("How many views did the coastal-alert clip receive?")
    contents = [{"slot": "content_1", "title": "Coastal winds"}, {"slot": "content_2", "title": "Coastal storm safety"}]
    sources = {"content_2": {"description": ("", "Coastal storm alert guidance.", "")}}
    resolved = bind_descriptive_targets(question, contents, sources)
    assert resolved.primary.action == "metric"
    assert resolved.primary.slots == ("content_2",)
    assert not resolved.analytical
    assert bind_descriptive_targets(question, contents, {}).primary.action == "limit"


def test_first_spoken_cue_keeps_verified_range_and_ignores_non_speech():
    identity = {"content_id": "i", "platform": "youtube", "transcript_revision": "r"}
    quality = {"status": "partial", "revision": "r", "raw_segments": [
        {"text": "[Music]", "start_time": 0, "end_time": 4},
        {"text": "Today the river changes.", "start_time": 4.14, "end_time": 8.27},
    ]}
    context = {"summary": {"goal_comparison": {"content_1": identity}},
               "content_evidence": {"content_1": {"quality": quality}}}
    opening = _first_spoken_citation("p", "content_1", context)
    assert (opening.text, opening.start_time, opening.end_time) == ("Today the river changes.", 4.14, 8.27)
    quality["revision"] = "old"
    assert _first_spoken_citation("p", "content_1", context) is None



@pytest.mark.parametrize("question,claim,relevant", [
    ("What colour is the status light?", 'The transcript says "Press the light to continue."', False),
    ("What colour is the status light?", 'The transcript says "The status light is amber."', True),
    ("What colour is the status light?", 'The transcript says "The status light is blue."', True),
    ("What colour is the status light?", 'The transcript says "If the status light is blue, press it."', False),
    ("What color was the notebook in the example?", 'The transcript says "Put the red pencil next to the notebook."', False),
    ("How many viewers registered after watching the clip?", 'The transcript says "Register at the end of the clip."', False),
    ("How many viewers registered after watching the clip?", 'The transcript says "15 viewers registered after watching the clip."', True),
    ("What is the main advice?", 'The transcript says "Use a short checklist."', True),
])
def test_answer_component_requires_the_requested_relation(question, claim, relevant):
    from app.llm.source_claims import addresses_requested_component

    assert addresses_requested_component(claim, question) is relevant


def test_explicit_timing_instructions_do_not_change_the_default_hook_rubric():
    from app.services.evidence_window import VERBAL_HOOK_SECONDS, requested_verbal_window, requires_verbal_timing

    assert VERBAL_HOOK_SECONDS == 8.0
    assert requested_verbal_window("Use the first 15 seconds.") == 15.0
    assert requires_verbal_timing("Give the timestamp where the term appears.")
    assert not requires_verbal_timing("Compare the opening passages.")



def test_unquoted_time_constraints_are_distinct_from_a_transcript_topic():
    from app.services.evidence_window import requested_verbal_window, requires_verbal_timing

    assert not requires_verbal_timing("What does Content 2 say about timestamps?")
    assert requested_verbal_window('What does Content 1 mean by "first three seconds"?') is None
    assert resolve_request("Quote Content 1 at 0:15.").primary.action == "limit"
    assert resolve_request("What is said in Content 1 between 12 and 20 seconds?").primary.action == "limit"



def test_source_directive_cannot_silently_switch_to_a_conflicting_video():
    plan = resolve_request("Use Content 2's description. What does Content 1 say?")
    assert plan.primary.action == "limit"


def test_unmatched_named_canonical_metric_requests_a_target():
    request = resolve_request("How many views did the gardening clip receive?")
    current = [{"slot": "content_1", "title": "Jet engines"}, {"slot": "content_2", "title": "Ocean currents"}]
    assert bind_descriptive_targets(request, current, {}).primary.action == "limit"



def test_introductory_video_role_does_not_turn_into_an_opening_request():
    plan = resolve_request("What purpose does each introductory clip serve?")
    assert plan.analytical.intent != "hook_analysis"
    explicit_opening = resolve_request("Explain Content 1's introduction.")
    assert explicit_opening.analytical.intent == "hook_analysis"

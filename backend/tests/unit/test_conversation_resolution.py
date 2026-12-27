
"""Conversation decisions against fixed, user-authored histories."""

import pytest

from app.models.chat import ChatMessage
from app.rag import context_builder
from app.rag.conversation_resolution import HISTORY_LIMIT, resolve_conversational_request, scoped_history
from app.rag.query_router import REFERENCE_CLARIFICATION, plan_operation
from app.services.embedding_service import EmbeddingInputError
from tests.unit.test_request_routing import current


def turns(*entries, project="p", session="s"):
    return [
        ChatMessage(message_id=f"m{i:02}", role=role, content=text, project_id=project, session_id=session,
                    created_at=f"2026-12-07T00:00:{i:02}+00:00")
        for i, (role, text) in enumerate(entries)
    ]


@pytest.mark.parametrize(("followup", "slot", "action"), [
    ("Explain why", "content_1", "analysis"),
    ("Tell me more", "content_1", "analysis"),
    ("Content 2", "content_2", "analysis"),
    ("What about the other video?", "content_2", "analysis"),
    ("Is my assumption correct?", "content_1", "analysis"),
    ("Suggest another approach", "content_1", "suggest"),
])
def test_clear_followups_inherit_analytical_task(followup, slot, action):
    history = turns(("user", "Analyze the storytelling approach in Content 1."),
                    ("assistant", "The description provides a practical framing."))
    plan = resolve_conversational_request(followup, history)
    assert plan.contextual and (plan.primary.slots, plan.primary.action) == ((slot,), action)
    assert "storytelling" in plan.effective_question


def test_unrelated_topic_change_clears_the_previous_video_task():
    history = turns(("user", "Analyze the storytelling approach in Content 1."),
                    ("assistant", "The description provides a practical framing."),
                    ("user", "What is photosynthesis?"),
                    ("assistant", "Plants convert light energy into chemical energy."))
    plan = resolve_conversational_request("Tell me more", history)
    assert plan.primary.action == "general" and "photosynthesis" in plan.effective_question
    assert "storytelling" not in plan.effective_question


@pytest.mark.parametrize("previous,question,slot,operation,subject", [
    ("Explain Content 1's opening.", "What does it say next?", "content_1", "source", "opening"),
    ("Summarize Content 2.", "Can you quote its opening?", "content_2", "source", "opening"),
    ("Explain Content 2's opening.", "How can I improve it?", "content_2", "recommend", "opening"),
    ("How many views does Content 1 have?", "What about the other one?", "content_2", "metric", None),
    ("How many views does Content 1 have?", "What about its likes?", "content_1", "metric", None),
    ("Explain the first video's opening.", "Who is its creator?", "content_1", "metric", None),
    ("Explain Content 1's opening.", "Now summarize Content 2.", "content_2", "source", None),
    ("Explain Content 1's opening.", "What does it say about improving focus?", "content_1", "source", None),
    ("Explain Content 1's opening.", "Can you summarize its description?", "content_1", "source", "description"),
    ("Compare both openings.", "How many views does the second one have?", "content_2", "metric", None),
    ("Discuss Content 2's transcript.", "Who created that video?", "content_2", "metric", None),
    ("Explain Content 1's opening.", "Can you quote the same video's opening?", "content_1", "source", "opening"),
])
def test_resolved_actions_and_subjects(previous, question, slot, operation, subject):
    history = turns(("user", previous))
    plan = resolve_conversational_request(question, history)
    assert plan.primary.slots == (slot,) and plan.primary.action == operation
    assert plan.primary.subject == subject
    assert plan.original_question == question
    assert plan_operation(plan.primary)["slot"] == slot


@pytest.mark.parametrize("history,question", [
    ([], "How can I improve it?"),
    ([("user", "Compare both openings.")], "How can I improve it?"),
    ([("user", "Compare both openings.")], "What about the other one?"),
    ([("user", "Explain Content 1's examples.")], "How many views does the second one have?"),
    ([("assistant", "Content 1 has 999 views.")], "What about its likes?"),
    ([("user", "Explain Content 1."), ("user", "Compare both videos.")], "What does it say?"),
    ([("user", "Talk about Content 1."), ("user", "x" * 1601 + " Content 2.")], "What does it say?"),
    ([("user", 'What does the phrase "Content 1" mean?')], "What does it say?"),
])
def test_unsafe_or_ambiguous_history_requires_clarification(history, question):
    plan = resolve_conversational_request(question, turns(*history))
    assert plan.primary.limitation == REFERENCE_CLARIFICATION
    assert plan.analytical is None and not plan.primary.slots


def test_comparative_metric_keeps_both_videos():
    plan = resolve_conversational_request(
        "Which one has more views?", turns(("user", "Compare both openings.")),
    )
    assert plan.primary.comparative and plan.primary.action == "metric_comparison"
    assert plan.primary.slots == ("content_1", "content_2")
    assert not plan.analytical


def test_referenced_comparison_complement_keeps_distinct_slots():
    plan = resolve_conversational_request("Compare it with Content 2", turns(("user", "Explain Content 1.")))
    assert plan.primary.comparative and plan.primary.slots == ("content_1", "content_2")
    assert plan.primary.text == "Compare Content 1 with Content 2"


def test_bounded_history_filters_project_session_and_has_stable_order():
    owner = turns(("user", "Explain Content 1."), ("assistant", "Old answer"))
    foreign = turns(("user", "Explain Content 2."), project="foreign")
    other = turns(("user", "Explain Content 2."), session="other")
    assert scoped_history([owner[1], *foreign, *other, owner[0]], "p", "s") == owner
    assert scoped_history(owner, "p", None) == []
    assert len(scoped_history(owner * 20, "p", "s")) == HISTORY_LIMIT


@pytest.mark.parametrize("adjacent,expected", [
    ([("assistant", REFERENCE_CLARIFICATION)], True),
    ([("assistant", "Which video are you referring to?")], True),
    ([], False),
    ([("assistant", "A provider error occurred")], False),
    ([("assistant", REFERENCE_CLARIFICATION), ("assistant", "A separate reply")], False),
    ([("user", "What does it say?"), ("assistant", REFERENCE_CLARIFICATION)], False),
])
def test_elliptical_reply_resumes_only_a_reliably_paired_pending_question(adjacent, expected):
    plan = resolve_conversational_request(
        "Content 2.", turns(("user", "How many views does it have?"), *adjacent),
    )
    assert plan.resumed is expected and plan.original_question == "Content 2."
    if expected:
        assert plan.primary.fields == ("views",) and plan.primary.slots == ("content_2",)
    else:
        assert plan.primary.limitation and not plan.analytical


def test_history_replays_contextual_turns_from_persisted_messages():
    history = turns(
        ("user", "How many views does Content 1 have?"), ("assistant", "Old output"),
        ("user", "What about the other one?"), ("assistant", "Another output"),
        ("user", "What about its likes?"), ("assistant", "Stale reported likes"),
    )
    answer = resolve_conversational_request("And its creator?", history)
    assert answer.primary.fields == ("creator",) and answer.primary.slots == ("content_2",)
    assert answer.history_messages_inspected == 6


def test_context_uses_only_authorized_scope_and_current_canonical_value(current):
    history = [
        *turns(("user", "How many views does Content 1 have?"), ("assistant", "Content 1 has 999999 views.")),
        *turns(("user", "How many views does Content 2 have?"), session="other"),
        *turns(("user", "How many views does Content 2 have?"), project="foreign"),
    ]
    question = "What about its views?"
    context = context_builder.build_rag_context("p", question, recent_messages=history, session_id="s")
    answer = context_builder.build_direct_answer_if_possible("p", question, context)["structured_answer"]
    assert not current and [(m.slot, m.value) for m in answer.metrics] == [("content_1", 10000)]
    assert "999999" not in context.structured_context


def test_mixed_followup_preserves_existing_t05_scopes_and_components(current):
    question = "Which video has more views, and explain its opening?"
    history = turns(("user", "Focus on Content 2."))
    ambiguous = context_builder.build_rag_context("p", question, recent_messages=history, session_id="s")
    # The same-turn both-video scope makes the pronoun ambiguous.
    assert ambiguous._request_plan.primary.action == "metric_comparison"
    assert ambiguous._request_plan.operations[1].limitation == REFERENCE_CLARIFICATION
    question = "Explain its opening, and which video has more views?"
    context = context_builder.build_rag_context("p", question, recent_messages=history, session_id="s")
    assert [op.slots for op in context._request_plan.operations] == [("content_2",), ("content_1", "content_2")]
    assert len(current) == 1 and current[0].slot == "content_2" and not current[0]._comparative


def test_long_resolved_query_reaches_existing_retrieval_budget_guard(current, monkeypatch):
    from app.rag import retrieval_service

    attempted = []
    def reject(text):
        attempted.append(text)
        raise EmbeddingInputError("controlled oversize")

    def retrieve(*, project_id, request):
        return retrieval_service._semantic_results(
            project_id=project_id, query=request.query, mode=request.retrieval_mode, top_k=4,
            platform=None, slot=request.slot, source_type=None, compatibility=None, point_ids=["point"],
        )

    monkeypatch.setattr(retrieval_service, "embed_query", reject)
    monkeypatch.setattr(context_builder, "retrieve_project_chunks", retrieve)
    question = "What does it say about " + "different punctuation " * 600 + "?"
    history = turns(("user", "Review Content 1's transcript."))
    with pytest.raises(retrieval_service.RetrievalValidationError, match="embedding input budget"):
        context_builder.build_rag_context("p", question, recent_messages=history, session_id="s")
    assert len(attempted) == 1 and attempted[0].startswith("What does Content 1 say about")
    assert attempted[0].count("different punctuation") == 600

def test_latest_named_focus_can_anchor_a_later_question_without_resuming_an_older_request():
    history = turns(
        ("user", "How many views does Content 1 have?"),
        ("assistant", "Previous result"),
        ("user", "Content 2."),
        ("assistant", "What would you like to know about this video?"),
    )
    plan = resolve_conversational_request("What about its views?", history)
    assert plan.primary.action == "metric" and plan.primary.slots == ("content_2",)


def test_unsupported_outcome_takes_precedence_over_ambiguous_history():
    history = turns(("user", "Compare both openings."))
    plan = resolve_conversational_request("What is its watch-through rate?", history)
    assert "no measurements" in plan.primary.limitation and not plan.analytical

def test_plural_comparison_does_not_reduce_multiple_references_to_one_slot():
    plan = resolve_conversational_request(
        "Compare its opening to the other video's opening.", turns(("user", "Explain Content 1.")),
    )
    assert plan.primary.limitation == REFERENCE_CLARIFICATION and not plan.analytical


def test_ordinal_follows_an_explicitly_ordered_pair():
    history = turns(("user", "Compare Content 2 and Content 1."))
    plan = resolve_conversational_request("How many likes does the first one have?", history)
    assert plan.primary.slots == ("content_2",) and plan.primary.fields == ("likes",)

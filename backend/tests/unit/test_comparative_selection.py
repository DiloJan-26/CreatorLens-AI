from dataclasses import replace

from app.rag.hybrid_search import HybridCandidate
from app.rag.reranker import rerank_candidates
from app.schemas.retrieval import RetrievalMode


def passage(chunk_id, slot, score, *, terms=0.0, text=None, source="transcript", start=0.0, end=4.0, position=0):
    return HybridCandidate(
        chunk_id=chunk_id, content_id=f"video-{slot}", slot=slot, platform="youtube",
        source_type=source, chunk_index=position, start_time=start, end_time=end,
        title=None, creator=None, citation_label=chunk_id, text=text or chunk_id,
        semantic_score=score, keyword_overlap_score=terms, grounded_keyword_overlap=terms,
        evidence_revision="source-revision",
    )


def select(*candidates, top_k=2, comparative=True, **kwargs):
    return rerank_candidates(
        list(candidates), mode=RetrievalMode.BALANCED_COMPARE, top_k=top_k, comparative=comparative, **kwargs,
    )


def ids(result):
    return [row.candidate.chunk_id for row in result]


def test_comparative_coverage_can_replace_only_a_near_tied_tail():
    first = passage("strong", "content_1", .82)
    tail = passage("tail", "content_1", .65)
    other = passage("near", "content_2", .64)
    assert ids(select(first, tail, other)) == ["strong", "near"]
    assert ids(select(first, tail, other, comparative=False)) == ["strong", "tail"]
    assert ids(select(first, tail, other, top_k=1)) == ["strong"]
    assert ids(select(first, tail, replace(other, semantic_score=.61))) == ["strong", "tail"]
    assert [row.final_score for row in select(first, tail, other)] == [.82, .64]


def test_coverage_keeps_two_relevant_slots_in_relevance_order():
    first = passage("first", "content_1", .67)
    other = passage("other", "content_2", .79)
    assert ids(select(first, other)) == ["other", "first"]


def test_corroborated_anchor_suppresses_weak_tail_and_preserves_lexical_fallback():
    strong = passage("dopamine", "content_1", .83, terms=1)
    football = passage("football", "content_2", .527)
    lexical = passage("independent", "content_1", 0, terms=.7)
    zero = passage("zero", "content_2", 0)
    assert ids(select(football, lexical, zero, strong, top_k=4)) == ["dopamine", "independent"]
    assert ids(select(football, strong, evidence_search=True)) == ["dopamine", "football"]
    assert ids(select(football, strong, embedding_model="different-fixture-model")) == ["dopamine", "football"]


def test_no_support_returns_empty_and_low_but_supported_paraphrase_survives():
    assert select(passage("weak", "content_1", .435), passage("weaker", "content_2", .372)) == []
    indirect = passage("indirect", "content_2", .473)
    assert ids(select(indirect)) == ["indirect"]
    assert ids(select(passage("unconfirmed-anchor", "content_1", .83), indirect)) == ["unconfirmed-anchor", "indirect"]


def test_exact_timed_duplicates_across_hook_and_transcript_collapse_but_other_occurrences_survive():
    hook = passage("a-hook", "content_1", .8, text="Repeated statement", source="hook")
    transcript = replace(hook, chunk_id="b-transcript", source_type="transcript")
    later = replace(transcript, chunk_id="c-later", start_time=21, end_time=25)
    other = passage("d-other", "content_2", .8, text="Repeated statement")
    assert ids(select(hook, transcript, later, other, top_k=8)) == ["a-hook", "c-later", "d-other"]


def test_distinct_untimed_positions_and_nonidentical_overlapping_text_survive():
    untimed = passage("a", "content_1", .8, text="Repeated statement", start=None, end=None)
    other_position = replace(untimed, chunk_id="b", chunk_index=1)
    first = passage("c", "content_1", .8, text="First exact span")
    overlapping = passage("d", "content_1", .8, text="First exact span and additional evidence")
    assert ids(select(untimed, other_position, first, overlapping, top_k=8)) == ["a", "b", "c", "d"]


def test_repeated_candidate_and_equal_scores_have_stable_order():
    first = passage("a", "content_1", .75)
    second = passage("b", "content_2", .75)
    assert ids(select(second, first, first, top_k=8)) == ["a", "b"]
    assert ids(select(first, second, first, top_k=8)) == ["a", "b"]

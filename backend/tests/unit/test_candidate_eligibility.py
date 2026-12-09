from copy import deepcopy

import pytest

from app.models.rag import RetrieveRequest, RetrievedChunk
from app.rag import chunk_builder, retrieval_service
from app.rag.context_builder import validate_retrieved_source
from app.rag.evidence_validation import SourceEvidence
from app.rag.hybrid_search import build_hybrid_candidates
from app.rag.index_compatibility import IndexCompatibility, SourceSnapshot
from app.rag.reranker import rerank_candidates
from app.schemas.retrieval import RetrievalMode


MODE = RetrievalMode.BALANCED_COMPARE


@pytest.fixture
def pipeline(monkeypatch):
    speech = "Dopamine participates in reward learning."
    football = "Football coaches drill defensive positioning."
    source1 = dict(
        platform="youtube", slot="content_1", description="A primer on neural signals",
        duration_seconds=30, transcript_evidence={"status": "partial", "raw_segments": [
            dict(segment_index=0, start_time=0.0, end_time=4.0, text=speech),
            dict(segment_index=1, start_time=11.0, end_time=15.0, text=football),
        ]},
    )
    source2 = dict(
        platform="youtube", slot="content_2", description=football, title="Dopamine football",
        transcript_available=False, transcript_evidence={"status": "unavailable"},
    )
    contents = {("video-1", "content_1", "youtube"): source1, ("video-2", "content_2", "youtube"): source2}
    revisions = {key: f"revision-{n}" for n, key in enumerate(contents, 1)}
    snapshot = SourceSnapshot(revisions, "fixture", contents)

    def row(chunk_id, source_type, text, n=1, start=None, end=None):
        return dict(chunk_id=chunk_id, project_id="project", platform="youtube", content_id=f"video-{n}",
                    slot=f"content_{n}", source_type=source_type, text=text, evidence_revision=f"revision-{n}",
                    start_time=start, end_time=end, citation_label=chunk_id, qdrant_point_id=f"point-{chunk_id}")

    rows = [
        row("dopamine", "hook", speech, start=0.0, end=4.0),
        row("football", "transcript", football, start=11.0, end=15.0),
        row("description", "description", "".join(chunk_builder.description_passage("youtube", source2)), n=2),
        row("metadata", "metadata", "Public views: 125"),
        row("phantom", "transcript", "Dopamine in a nonexistent second transcript.", n=2),
    ]
    state = {"ready": True}
    hits, observations, searches = [], [], []
    compatibility = IndexCompatibility("fixture", "index-v1:test", 2)
    monkeypatch.setattr(retrieval_service, "get_project_record", lambda _: {"id": "project"})
    monkeypatch.setattr(retrieval_service, "get_rag_chunks", lambda _: deepcopy(rows))
    monkeypatch.setattr(retrieval_service, "read_source_snapshot", lambda _: snapshot)
    monkeypatch.setattr(retrieval_service, "_vector_index", lambda *args: (
        ("ready", compatibility, [r["qdrant_point_id"] for r in rows]) if state["ready"]
        else ("reindex_required", compatibility, [])
    ))
    monkeypatch.setattr(retrieval_service, "embed_query", lambda _: [0.1, 0.2])

    def search(**kwargs):
        searches.append(kwargs)
        return deepcopy(hits)

    def rank(candidates, **kwargs):
        observations[:] = candidates
        return rerank_candidates(candidates, **kwargs)

    monkeypatch.setattr(retrieval_service, "search_project_chunks", search)
    monkeypatch.setattr(retrieval_service, "rerank_candidates", rank)
    monkeypatch.setattr(retrieval_service, "start_retrieval_run", lambda **_: None)
    monkeypatch.setattr(retrieval_service, "complete_retrieval_run", lambda *_, **__: None)
    monkeypatch.setattr(retrieval_service, "fail_retrieval_run", lambda *_, **__: None)

    def run(query, purpose="assistant", **kwargs):
        return retrieval_service.retrieve_project_chunks("project", RetrieveRequest(
            query=query, retrieval_mode=MODE, purpose=purpose, **kwargs,
        ))

    return rows, hits, run, observations, searches, state


def hit(row, score=0.8, **changes):
    payload = {k: v for k, v in row.items() if k != "qdrant_point_id"}
    return dict(point_id=row["qdrant_point_id"], payload={**payload, **changes}, score=score)


def test_dopamine_query_no_longer_fills_with_unrelated_football(pipeline):
    rows, _, run, selected, _, state = pipeline
    question = "Compare how both videos explain dopamine"
    generated = build_hybrid_candidates(question, rows[:3], [])
    assert {candidate.chunk_id for candidate in generated} == {"dopamine", "football", "description"}
    assert next(c for c in generated if c.chunk_id == "football").keyword_overlap_score == 0

    state["ready"] = False
    response = run(question)
    assert [r.chunk_id for r in response.results] == ["dopamine"]
    assert selected[0].semantic_score == 0 and selected[0].keyword_overlap_score > 0
    assert any("Content 2" in note for note in response.evidence_limitations)


@pytest.mark.parametrize("query,keywords", [("Pleasurable anticipation", False), ("Explain dopamine", True)])
def test_positive_semantic_signal_admits_paraphrase_and_hybrid(pipeline, query, keywords):
    rows, hits, run, selected, _, _ = pipeline
    hits[:] = [hit(rows[0])]
    assert [r.chunk_id for r in run(query).results] == ["dopamine"]
    assert selected[0].semantic_score == 0.8
    assert bool(selected[0].keyword_overlap_score) is keywords


def test_generic_words_and_generated_description_header_do_not_supply_lexical_support(pipeline):
    _, _, run, _, _, state = pipeline
    state["ready"] = False
    assert run("Explain the opening hook of content one and give a transcript summary").results == []
    assert run("Dopamine", slot="content_2", source_type="description").results == []
    results = run("Defensive positioning", slot="content_2", source_type="description").results
    assert [r.chunk_id for r in results] == ["description"]


@pytest.mark.parametrize("damage", [{"evidence_revision": "stale"}, {"project_id": "wrong"}, {"content_id": "wrong"}])
def test_invalid_vector_can_only_leave_independent_lexical_support(pipeline, damage):
    rows, hits, run, selected, _, _ = pipeline
    hits[:] = [hit(rows[0], **damage)]
    assert run("Unrelated query").results == []
    assert [r.chunk_id for r in run("Explain dopamine").results] == ["dopamine"]
    assert selected[0].semantic_score == 0


def test_weak_positive_vector_is_a_minimum_signal_not_a_relevance_claim(pipeline):
    rows, hits, run, selected, _, _ = pipeline
    hits[:] = [hit(rows[1], score=.001)]
    response = run("Explain dopamine")
    assert [row.chunk_id for row in response.results] == ["dopamine"]
    # T03 still admits positive signals to the pool. T04 filters the final evidence.
    assert next(row for row in selected if row.chunk_id == "football").semantic_score == .001


def test_explicit_scope_and_metadata_eligibility_before_vector_search(pipeline):
    rows, hits, run, _, searches, _ = pipeline
    hits[:] = [hit(rows[0]), hit(rows[2]), hit(rows[3]), hit(rows[4])]
    assistant = run("Defensive positioning", slot="content_2")
    assert [r.chunk_id for r in assistant.results] == ["description"]
    assert searches[-1]["point_ids"] == ["point-description"]
    run("Explain public views")
    assert all("point-metadata" not in search["point_ids"] for search in searches)
    evidence = run("Views", purpose="evidence_search", source_type="metadata")
    assert [r.chunk_id for r in evidence.results] == ["metadata"]
    assert evidence.diagnostics.vector_matches == 1


def test_stale_wrong_content_and_misattributed_text_cannot_use_lexical_path(pipeline):
    rows, _, run, _, _, state = pipeline
    state["ready"] = False
    authentic = rows[0].copy()
    for changes in (
        {"evidence_revision": "stale"}, {"content_id": "other"}, {"project_id": "other"},
        {"text": "Dopamine cures disease."}, {"end_time": 3.9},
    ):
        rows[0] = {**authentic, **changes}
        assert run("Explain dopamine").results == []


def test_split_description_without_transcript_passes_prefilter_and_citation_check(monkeypatch, offline_embedding_budget):
    description = "A distinctive caption about astronomy. " * 240 + "Final sentence."
    item = dict(id="video", slot="content_1", platform="youtube", url="https://fixture.invalid/video",
                description=description, transcript_available=False)
    monkeypatch.setattr(chunk_builder, "_metric_source_text", lambda *args: "")
    chunks = chunk_builder._build_platform_chunks("project", "content_1", "youtube", item, [])
    descriptions = [c for c in chunks if c.source_type == "description"]
    assert len(descriptions) > 1
    assert "".join(SourceEvidence(item).lexical_text(c.model_dump()) for c in descriptions) == description
    first = descriptions[0]
    reported = RetrievedChunk(**first.model_dump(), score=.7)
    intelligence = {
        "summary": {"goal_comparison": {"content_1": {
            "content_id": "video", "platform": "youtube", "transcript_revision": first.evidence_revision,
        }}},
        "content_evidence": {"content_1": {
            "quality": {"status": "unavailable"},
            "description": chunk_builder.description_passage("youtube", item),
        }},
    }
    assert validate_retrieved_source(reported, first.model_dump(), "project", intelligence) is None
    forged = reported.model_copy(update={"text": "A fabricated description"})
    assert validate_retrieved_source(forged, {**first.model_dump(), "text": forged.text}, "project", intelligence)


def test_valid_transcript_cannot_authorize_a_forged_description_or_out_of_window_hook():
    segment = dict(segment_index=2, start_time=11.0, end_time=15.0, text="Football drills begin.")
    item = dict(platform="youtube", slot="content_1", description="Public caption",
                transcript_evidence=dict(status="valid", raw_segments=[segment]))
    source = SourceEvidence(item)
    assert source.lexical_text(dict(source_type="description", text="Forged caption")) is None
    assert source.lexical_text(dict(source_type="hook", **segment)) is None
    assert source.lexical_text(dict(source_type="transcript", **segment)) == segment["text"]
    fragment = dict(segment, text="drills begin.")
    assert source.lexical_text(dict(source_type="transcript", **fragment)) == fragment["text"]
    assert source.lexical_text(dict(source_type="transcript", **{**fragment, "end_time": 14.0})) is None


def test_comparative_insufficiency_distinguishes_available_sources_from_absence(pipeline):
    rows, hits, run, _, _, _ = pipeline
    hits[:] = [hit(rows[0], score=.83), hit(rows[2], score=.527)]
    both = run("Compare how both videos explain dopamine")
    assert {r.slot for r in both.results} == {"content_1"}
    assert any("Content 2. Source passages exist" in note for note in both.evidence_limitations)
    single = run("Compare how both videos explain dopamine", slot="content_1")
    assert {r.slot for r in single.results} == {"content_1"}
    assert not any("Content 2" in note for note in single.evidence_limitations)
    verbal = run("Compare the transcript passages about dopamine in both videos", source_type="hook")
    assert any("No eligible source passage was available for Content 2" in note for note in verbal.evidence_limitations)


def test_evidence_search_retains_the_weak_vector_for_inspection(pipeline):
    rows, hits, run, _, _, _ = pipeline
    hits[:] = [hit(rows[0], score=.83), hit(rows[2], score=.2)]
    response = run("Compare both videos on dopamine", purpose="evidence_search")
    assert {r.chunk_id for r in response.results} == {"dopamine", "description"}
    assert "balance" not in response.diagnostics.weights

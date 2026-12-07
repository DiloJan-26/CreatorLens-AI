from dataclasses import replace

import pytest

from app.models.rag import RetrievedChunk
from app.rag import chunk_builder as builder, hybrid_search
from app.rag.context_builder import validate_retrieved_source
from app.services.hash_service import hash_chunk


def segment(index, text, start, end):
    return dict(segment_index=index, text=text, start_time=start, end_time=end)


def chunks(monkeypatch, segments, *, description=None, title="Example", project="project", slot="content_1"):
    monkeypatch.setattr(builder, "_metric_source_text", lambda *_: "")
    return builder._build_platform_chunks(
        project, slot, "youtube",
        dict(id=slot, slot=slot, platform="youtube", url="https://fixture.invalid/example",
             title=title, description=description, duration_seconds=30,
             transcript_language="en", transcript_source="synthetic_fixture"),
        segments,
    )


def test_short_source_preserves_previous_text_and_grouping(monkeypatch, offline_embedding_budget):
    result = chunks(monkeypatch, [segment(0, "An opening.", 0, 2), segment(1, "A later line.", 8, 12)],
                    description="A brief description.")
    assert [c.source_type for c in result] == ["metadata", "description", "hook", "transcript"]
    assert result[2].text == "An opening."
    assert (result[2].start_time, result[2].end_time) == (0, 2)
    assert result[3].text == "An opening. A later line."
    assert (result[3].start_time, result[3].end_time) == (0, 12)


@pytest.mark.parametrize("middle_length, expected", [(16, [[0, 1], [1, 2]]), (27, [[0, 1], [2]])])
def test_grouping_checks_token_budget_before_keeping_overlap(offline_embedding_budget, middle_length, expected):
    budget = replace(offline_embedding_budget, max_tokens=50)
    segments = [
        segment(0, "! " * 10, 0, 2),
        segment(1, "? " * middle_length, 2, 4),
        segment(2, ". " * 25, 4, 6),
    ]
    groups = builder._transcript_chunk_segments(segments, budget)
    assert [[s["segment_index"] for s in group] for group in groups] == expected
    assert all(budget.fits(builder._segments_text(group)) for group in groups)


@pytest.mark.parametrize("text", ["!" * 5000, ("字!?🙂" * 1200) + "Tail.", "z" * 7000])
def test_exact_coverage_for_difficult_text_without_word_breaks(offline_embedding_budget, text):
    budget = offline_embedding_budget
    assert not budget.fits(text)
    pieces = builder._split_token_text(text, budget)
    assert len(pieces) > 1
    assert "".join(pieces) == text
    assert all(piece.strip() and budget.fits(piece) for piece in pieces)


def test_transcript_and_hook_split_keep_parent_identity_and_exact_passages(monkeypatch, offline_embedding_budget):
    text = " \t" * 1300 + "First bit. " * 300 + "Distinctive ending.  \n"
    originals = [segment(9, text, 0, 7)]
    result = chunks(monkeypatch, originals)
    assert [(c.chunk_id, c.chunk_hash, c.content_hash) for c in result] == [
        (c.chunk_id, c.chunk_hash, c.content_hash) for c in chunks(monkeypatch, originals)
    ]
    other_project = chunks(monkeypatch, originals, project="other")
    other_slot = chunks(monkeypatch, originals, slot="content_2")
    assert len({c.chunk_id for c in result + other_project + other_slot}) == 3 * len(result)
    for kind in ("hook", "transcript"):
        split = [c for c in result if c.source_type == kind]
        assert len(split) > 1
        assert "".join(c.text for c in split) == text
        assert len({c.citation_label for c in split}) == len(split)
        assert all("segment 9" in c.citation_label and "parent range" in c.citation_label for c in split)
        assert all((c.start_time, c.end_time) == (0, 7) and c.evidence_revision == split[0].evidence_revision for c in split)
        assert all(c.chunk_hash == hash_chunk(c.text) and offline_embedding_budget.fits(c.text) for c in split)

        record = split[0].model_dump()
        candidate = hybrid_search.build_hybrid_candidates("First bit", [record], [])[0]
        assert candidate.text == record["text"]
        found = RetrievedChunk(**record, score=0.5)
        context = dict(summary={"goal_comparison": {"content_1": dict(
            content_id="content_1", platform="youtube", transcript_revision=found.evidence_revision)}},
            content_evidence={"content_1": dict(quality={"status": "partial"}, duration=30)})
        assert validate_retrieved_source(found, record, "project", context) is None
        assert validate_retrieved_source(found, record, "other", context)
        assert validate_retrieved_source(found.model_copy(update={"content_id": "content_2"}), record, "project", context)
        assert validate_retrieved_source(found.model_copy(update={"text": found.text + "x"}), record, "project", context)
        assert validate_retrieved_source(found.model_copy(update={"end_time": 5}), record, "project", context)


def test_long_description_without_transcript_and_long_metadata_split(monkeypatch, offline_embedding_budget):
    description = "Sentence. " * 600 + "Last description sentence."
    title = "Long title. " * 450 + "Last title."
    result = chunks(monkeypatch, [], description=description, title=title)
    desc = [c for c in result if c.source_type == "description"]
    meta = [c for c in result if c.source_type == "metadata"]
    assert len(desc) > 1 and len(meta) > 1
    assert not any(c.source_type in {"hook", "transcript"} for c in result)
    assert f"Description: {description}\n" in "".join(c.text for c in desc)
    assert f"Title: {title}\n" in "".join(c.text for c in meta)
    assert "\nViews: Unavailable\nLikes: Unavailable\n" in "".join(c.text for c in meta)
    assert all(c.content_id == "content_1" and c.start_time is None and c.end_time is None
               and offline_embedding_budget.fits(c.text) for c in result)

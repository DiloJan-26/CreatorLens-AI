from app.models.video import TranscriptSegment, VideoExtractionResult, VideoMetadata
from app.rag import indexing_service
from app.services import project_service


def _extraction_result() -> VideoExtractionResult:
    return VideoExtractionResult(
        metadata=VideoMetadata(
            platform="youtube",
            url="https://youtu.be/AbC_123-xYz",
            title="Cached title",duration_seconds=30,transcript_evidence={"provenance":{"extraction_policy":"bounded-native-1.0.0"}},
            extraction_status="ready",
            transcript_available=True,
            transcript_segment_count=1,
        ),
        transcript_segments=[
            TranscriptSegment(segment_index=0, start_time=0, end_time=2, text="Evidence")
        ],
    )


def test_valid_cache_hit_skips_extraction(monkeypatch) -> None:
    result = _extraction_result()
    content_hash, metadata_hash, transcript_hash = project_service._cache_hashes(result)
    cached = {
        "content_item_id": "cached-item",
        "content_hash": content_hash,
        "metadata_hash": metadata_hash,
        "transcript_hash": transcript_hash,
        "metadata": result.metadata.model_dump(mode="json"),
        "segments": [segment.model_dump(mode="json") for segment in result.transcript_segments],
    }
    stored: dict[str, object] = {}
    monkeypatch.setattr(project_service, "get_cached_extraction", lambda *_: cached)
    monkeypatch.setattr(
        project_service,
        "_extract_url",
        lambda **_: (_ for _ in ()).throw(AssertionError("extractor was called")),
    )
    monkeypatch.setattr(
        project_service,
        "upsert_video_metadata",
        lambda **kwargs: stored.update(kwargs) or {"id": "new-item"},
    )
    monkeypatch.setattr(project_service, "replace_transcript_segments", lambda **_: None)
    monkeypatch.setattr(project_service, "update_content_cache_identity", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(project_service, "update_content_cache_observation", lambda *_args, **_kwargs: None)

    status = project_service._extract_and_store_platform(
        project_id="project-2",
        slot="content_1",
        platform="youtube",
        url="https://www.youtube.com/watch?v=AbC_123-xYz&utm_source=test",
    )

    assert status == "partial"  # Legacy fixture has no verified language/provenance.
    assert stored["normalized_url"] == "https://www.youtube.com/watch?v=AbC_123-xYz"


def test_compatible_embedding_cache_skips_embedding_and_qdrant(monkeypatch, offline_vector_index):
    state = offline_vector_index
    assert indexing_service.index_project(state.project_id).status == "indexed"
    first = list(state.embeddings)

    def unexpected(*args, **kwargs):
        raise AssertionError("Verified points should not be written again.")

    monkeypatch.setattr(indexing_service, "upsert_chunk_vectors", unexpected)
    result = indexing_service.index_project(state.project_id)
    assert result.status == "indexed"
    assert "reused" in result.message.lower()
    assert state.embeddings == first
    assert len(state.publications) == 1


def test_cached_vector_is_not_reused_for_a_different_project(offline_vector_index):
    # Owned index reuse now requires the same project even for identical passages.
    state = offline_vector_index
    index = indexing_service.index_project
    assert index(state.project_id).status == "indexed"
    state.chunks[:] = [chunk.model_copy(update={"project_id": "another-project"}) for chunk in state.chunks]
    assert index("another-project").status == "indexed"
    assert len(state.embeddings) == 4

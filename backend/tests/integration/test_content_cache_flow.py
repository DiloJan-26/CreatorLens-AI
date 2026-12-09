from app.core.config import get_settings
from app.models.video import TranscriptSegment, VideoExtractionResult, VideoMetadata
from app.rag import indexing_service
from app.services import project_service


def test_repeated_url_reuses_extraction_and_index(monkeypatch, offline_vector_index) -> None:
    extraction_calls = 0
    persisted: dict[str, object] = {}
    result = VideoExtractionResult(
        metadata=VideoMetadata(
            platform="youtube",
            url="https://youtu.be/AbC_123-xYz",
            title="Reusable evidence",duration_seconds=30,transcript_evidence={"provenance":{"extraction_policy":"bounded-native-1.0.0"}},
            extraction_status="ready",
            transcript_available=True,
            transcript_segment_count=1,
        ),
        transcript_segments=[TranscriptSegment(segment_index=0, text="Evidence")],
    )

    def cached(_normalized_url: str):
        if "hashes" not in persisted:
            return None
        content_hash, metadata_hash, transcript_hash = persisted["hashes"]
        return {
            "content_item_id": "item-1",
            "content_hash": content_hash,
            "metadata_hash": metadata_hash,
            "transcript_hash": transcript_hash,
            "metadata": persisted.get("metadata", result.metadata.model_dump(mode="json")),
            "segments": [
                segment.model_dump(mode="json")
                for segment in result.transcript_segments
            ],
        }

    def extract(**_kwargs):
        nonlocal extraction_calls
        extraction_calls += 1
        return result.model_copy(deep=True)

    monkeypatch.setattr(project_service, "get_cached_extraction", cached)
    monkeypatch.setattr(project_service, "_extract_url", extract)
    monkeypatch.setattr(
        project_service,
        "upsert_video_metadata",
        lambda **kwargs: persisted.update({"metadata": kwargs["metadata"].model_dump(mode="json")}) or {"id": "item-1"},
    )
    monkeypatch.setattr(project_service, "replace_transcript_segments", lambda **_: None)
    monkeypatch.setattr(
        project_service,
        "update_content_cache_identity",
        lambda _item_id, **hashes: persisted.update(
            {"hashes": (hashes["content_hash"], hashes["metadata_hash"], hashes["transcript_hash"])}
        ),
    )

    for _ in range(2):
        project_service._extract_and_store_platform(
            project_id="project-1",
            slot="content_1",
            platform="youtube",
            url="https://www.youtube.com/watch?v=AbC_123-xYz",
        )

    assert extraction_calls == 1

    state = offline_vector_index
    assert indexing_service.index_project(state.project_id).status == "indexed"
    initial_embeddings = list(state.embeddings)
    initial_point_count = state.client.count(get_settings().qdrant_collection).count
    assert indexing_service.index_project(state.project_id).status == "indexed"
    assert state.embeddings == initial_embeddings == [chunk.text for chunk in state.chunks]
    assert state.client.count(get_settings().qdrant_collection).count == initial_point_count == len(state.chunks)
    assert len(state.publications) == 1

"""Synthetic evidence accepted through the same SQL boundary as worker extraction."""

from uuid import NAMESPACE_URL, UUID, uuid5

from app.db.repositories import storage_repository as storage
from app.models.rag import OwnedIndexChunk
from app.models.video import TranscriptSegment, VideoExtractionResult, VideoMetadata
from app.services.evidence_quality import validate_extraction
from app.services.project_service import _cache_hashes


PRODUCTION_TIMESTAMP = float.fromhex("0x1.9828f5c28f5c2p+7")
PRODUCTION_READBACK_TIMESTAMP = float.fromhex("0x1.9828f5c28f5c3p+7")


def persist_slot(project_id, slot="content_1", *, title="Fixture evidence", captions=False, views=12, caption_end=4.0):
    project = storage.get_project_record(project_id)
    segments = [TranscriptSegment(segment_index=0, start_time=0, end_time=caption_end,
                                  text="Synthetic caption with support.")] if captions else []
    result = validate_extraction(VideoExtractionResult(
        metadata=VideoMetadata(
            platform=project[f"{slot}_platform"], slot=slot, url=project[f"{slot}_url"],
            title=title, views=views, extraction_status="ready" if captions else "partial",
        ),
        transcript_segments=segments,
    ))
    content_hash, metadata_hash, transcript_hash = _cache_hashes(result)
    return storage.persist_extraction_slot(
        project_id, slot, result, normalized_url=result.metadata.url, reused_cache=False,
        content_hash=content_hash, metadata_hash=metadata_hash, transcript_hash=transcript_hash,
    )


def owned_chunk(claim, slot="content_1"):
    source = storage.get_video_by_project_slot(claim.project_id, slot)
    chunk_id = str(uuid5(NAMESPACE_URL, f"creatorlens-receipt-fixture:{claim.job_id}:{slot}"))
    publication_id = claim.publication_id
    return OwnedIndexChunk(
        chunk_id=chunk_id, project_id=claim.project_id, content_id=source["id"], slot=slot,
        platform=source["platform"], source_type="metadata", chunk_index=0, text="Fixture evidence",
        content_hash=source["content_hash"],
        evidence_revision=source["transcript_evidence"]["revision"], citation_label="Fixture",
        qdrant_point_id=str(uuid5(UUID(publication_id), chunk_id)), publication_id=publication_id,
    )

"""Identity shared by index publication, cache reuse and both retrieval paths."""

from dataclasses import dataclass, field
import math
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from app.models.rag import RagChunk
from app.models.video import TranscriptSegment, VideoExtractionResult, VideoMetadata
from app.services.embedding_service import EmbeddingSpace, get_embedding_space
from app.services.evidence_quality import EVIDENCE_POLICY_VERSION, validate_extraction
from app.services.hash_service import hash_chunk, hash_embedding, hash_payload
from app.services.storage_compat_service import list_metric_source_records, list_video_records, get_transcript_segments


CHUNKING_POLICY = "source-aware-token-budget-v1"
TRANSCRIPT_MIN_CHARS = 500
TRANSCRIPT_MAX_CHARS = 900

ChunkRecord = dict[str, Any]


@dataclass(frozen=True)
class IndexCompatibility:
    model: str
    version: str
    dimension: int

    @classmethod
    def current(cls) -> "IndexCompatibility":
        space: EmbeddingSpace = get_embedding_space()
        policy = hash_payload({
            "space": space.version,
            "chunking": CHUNKING_POLICY,
            "transcript_character_targets": [TRANSCRIPT_MIN_CHARS, TRANSCRIPT_MAX_CHARS],
            "evidence": EVIDENCE_POLICY_VERSION,
        })
        return cls(space.model, f"index-v1:{policy}", space.dimension)

    def embedding_hash(self, text_hash: str, revision: str) -> str:
        return hash_embedding(
            chunk_hash=text_hash, model_name=self.model,
            model_version=self.version, evidence_revision=revision,
        )

    def matches(self, record: ChunkRecord) -> bool:
        revision = record.get("evidence_revision")
        text = record.get("text")
        if not revision or not isinstance(text, str) or not text.strip():
            return False
        text_hash = hash_chunk(text)
        return (
            record.get("embedding_model_name") == self.model
            and record.get("embedding_model_version") == self.version
            and record.get("chunk_hash") == text_hash
            and record.get("embedding_hash") == self.embedding_hash(text_hash, revision)
        )


# Capture represented source fields without operational counters or raw transcript copies.
_SOURCE_FIELDS = (
    "id", "slot", "platform", "title", "creator", "description", "caption", "views",
    "likes", "comments", "reactions", "shares", "engagement_rate", "follower_count",
    "subscriber_count", "duration_seconds", "upload_date", "hashtags", "transcript_language",
    "detected_language", "transcript_source", "missing_fields", "metric_source_note",
    "transcript_source_note", "content_hash", "metadata_hash", "transcript_hash",
    "transcript_segment_count", "transcript_available", "extraction_status",
)


@dataclass(frozen=True)
class SourceSnapshot:
    revisions: dict[tuple[str, str, str], str | None]
    fingerprint: str
    # Retrieved with the existing snapshot read; operational fields are not part
    # of compatibility equality.
    contents: dict[tuple[str, str, str], ChunkRecord] = field(default_factory=dict, compare=False, repr=False)

    def owns(self, record: ChunkRecord, project_id: str) -> bool:
        key = (record.get("content_id"), record.get("slot"), record.get("platform"))
        if record.get("project_id") != project_id or key not in self.revisions:
            return False
        revision = record.get("evidence_revision")
        return bool(revision) and self.revisions[key] == revision


def read_source_snapshot(project_id: str) -> SourceSnapshot:
    items = list_video_records(project_id)
    sources = []
    revisions = {}
    contents = {}
    for item in items:
        evidence = item.get("transcript_evidence") or {}
        revision = evidence.get("revision")
        key = (item["id"], item["slot"], item["platform"])
        if not revision or evidence.get("policy_version") != EVIDENCE_POLICY_VERSION:
            # Older snapshots may lack validation metadata but still have usable stored evidence.
            segments = get_transcript_segments(project_id, item["platform"], item["slot"])
            checked = validate_extraction(VideoExtractionResult(
                metadata=VideoMetadata.model_validate(item),
                transcript_segments=[TranscriptSegment.model_validate(segment) for segment in segments],
            ))
            evidence = checked.metadata.transcript_evidence
            revision = evidence["revision"]
        contents[key] = {**item, "transcript_evidence": evidence}
        revisions[key] = revision
        sources.append({
            **{name: item.get(name) for name in _SOURCE_FIELDS},
            "revision": revision,
        })
    # Public native metrics are mirrored from the source snapshot. The resolver
    # refreshes their timestamps on reads, which must not change index identity.
    metrics = [row for row in list_metric_source_records(project_id)
               if row.get("source_method") != "public_extractor"]
    digest = hash_payload({
        "sources": sorted(hash_payload(source) for source in sources),
        "metric_sources": sorted(hash_payload(record) for record in metrics),
    })
    return SourceSnapshot(revisions, digest, contents)


def point_payload(chunk: RagChunk) -> ChunkRecord:
    return chunk.model_dump(exclude={"qdrant_point_id"})


def manifest_point_ids(records: list[ChunkRecord], snapshot: SourceSnapshot) -> dict[str, str]:
    """An ID binds a point to its payload and to the complete source generation."""
    entries = {
        record["chunk_id"]: hash_payload({
            key: value for key, value in record.items() if key != "qdrant_point_id"
        })
        for record in records
    }
    generation = hash_payload([snapshot.fingerprint, sorted(entries.items())])
    return {
        chunk_id: str(uuid5(NAMESPACE_URL, f"creatorlens-index:{generation}:{chunk_id}"))
        for chunk_id in entries
    }


def published_point_ids(
    project_id: str,
    records: list[ChunkRecord],
    snapshot: SourceSnapshot,
    compatibility: IndexCompatibility,
) -> list[str]:
    if (not records or len({row.get("publication_id") for row in records}) != 1
            or not all(snapshot.owns(row, project_id) and compatibility.matches(row) for row in records)):
        return []
    ids = manifest_point_ids(records, snapshot)
    if len(ids) != len(records) or any(row.get("qdrant_point_id") != ids[row["chunk_id"]] for row in records):
        return []
    return list(ids.values())


def matches_payload_field(key: str, expected: Any, returned: Any) -> bool:
    if key not in {"start_time", "end_time"}:
        return expected == returned
    if expected is None or returned is None:
        return expected is None and returned is None
    for value in (expected, returned):
        if type(value) not in (int, float) or value < 0:
            return False
        if type(value) is float and not math.isfinite(value):
            return False
    # Compare integers exactly. Converting them to float could hide a mismatch.
    return expected == returned or (
        type(expected) is float and type(returned) is float
        and math.nextafter(expected, returned) == returned
    )


def matches_point(record: ChunkRecord, payload: Any, point_id: str) -> bool:
    """Check every schema field, including the SQL link and exact represented text."""
    return isinstance(payload, dict) and record.get("qdrant_point_id") == point_id and all(
        key in payload and matches_payload_field(key, value, payload[key])
        for key, value in record.items() if key != "qdrant_point_id"
    )

import logging
from typing import Any

from sqlalchemy import and_, or_, select

from app.core.failures import Failure, OperationFailure
from app.core.logging import report_failure
from app.db.models.extraction_receipt import ExtractionReceipt
from app.db.models.project import Project
from app.db.models.content_item import ContentItem
from app.db.models.metadata_snapshot import MetadataSnapshot
from app.db.models.transcript_segment import TranscriptSegment as StoredSegment

from app.db.repositories.chat_repository import ChatRepository
from app.db.repositories.content_item_repository import ContentItemRepository
from app.db.repositories.evidence_chunk_repository import EvidenceChunkRepository
from app.db.repositories.extraction_receipt_repository import (
    SLOTS, source_fingerprint, verified_publication_digest, verify_receipt, verify_receipts,
)
from app.db.repositories.metadata_repository import MetadataRepository
from app.db.repositories.metric_source_repository import MetricSourceRepository
from app.db.repositories.project_repository import ProjectRepository
from app.db.repositories.transcript_repository import TranscriptRepository
from app.db.session import database_session
from app.models.rag import RagChunk
from app.models.video import TranscriptSegment, VideoExtractionResult, VideoMetadata
from app.services.execution_authority import (
    ExecutionRejected, check_live_deadline, current_execution, database_now, fence, fence_write,
    lock_execution_project, reject, require_execution,
)


logger = logging.getLogger(__name__)


def init_db() -> None:
    """Schema creation is owned by Alembic; retained for the V1 startup contract."""


def create_project_record(
    project_id: str,
    status: str,
    youtube_url: str | None = None,
    instagram_url: str | None = None,
    content_1_url: str | None = None,
    content_2_url: str | None = None,
    content_1_platform: str | None = None,
    content_2_platform: str | None = None,
) -> dict[str, Any]:
    first_url = content_1_url or youtube_url
    second_url = content_2_url or instagram_url
    if first_url is None or second_url is None:
        raise ValueError("Both content URLs are required.")
    with database_session() as session:
        return ProjectRepository(session).create(
            project_id=project_id,
            content_1_url=first_url,
            content_2_url=second_url,
            content_1_platform=content_1_platform or "youtube",
            content_2_platform=content_2_platform or "instagram",
            youtube_url=youtube_url,
            instagram_url=instagram_url,
            status=status,
        )


def update_project_status(project_id: str, status: str) -> None:
    with database_session() as session:
        job = fence_write(session, project_id, "project_status", "extraction")
        if job is not None:
            session.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
            check_live_deadline(session, job, current_execution.get(), "project_status")
        ProjectRepository(session).update_status(project_id, status)


def get_project_record(project_id: str) -> dict[str, Any] | None:
    with database_session() as session:
        return ProjectRepository(session).get(project_id)


def list_project_records(limit: int = 20) -> list[dict[str, Any]]:
    with database_session() as session:
        return ProjectRepository(session).list(limit)


def upsert_video_metadata(
    project_id: str,
    metadata: VideoMetadata,
    slot: str | None = None,
    normalized_url: str | None = None,
) -> dict[str, Any]:
    content_slot = _content_slot(slot or metadata.slot or metadata.platform)
    with database_session() as session:
        fence_write(session, project_id, "metadata_persistence", "extraction")
        item, snapshot = _write_metadata(session, project_id, metadata, content_slot, normalized_url)
        return MetadataRepository.merge_record(ContentItemRepository.base_record(item), snapshot)


def _write_metadata(session, project_id, metadata, slot, normalized_url):
    item = ContentItemRepository(session).upsert(
        project_id=project_id,
        slot=slot,
        platform=metadata.platform,
        url=metadata.url,
        extraction_status=metadata.extraction_status,
        transcript_available=metadata.transcript_available,
        transcript_segment_count=metadata.transcript_segment_count,
        normalized_url=normalized_url,
    )
    return item, MetadataRepository(session).create_snapshot(content_item=item, metadata=metadata)


def persist_metadata_checkpoint(project_id, slot, metadata, canonical, settings):
    """Commit exact, validated metadata before transcript work, without a receipt."""
    from app.extraction.cache import METADATA_CAPTURE, seal_snapshot, validated_metadata
    from app.extraction.policy import input_url
    from app.services.project_service import _cache_hashes

    boundary = "metadata_checkpoint"
    claim = require_execution(boundary, "extraction")
    if project_id != claim.project_id or slot not in SLOTS:
        reject("EXECUTION_OWNERSHIP_MISMATCH", boundary, claim, slot=slot)
    try:
        with database_session() as session:
            job, _ = fence(session, claim, boundary)
            project = lock_execution_project(session, claim, boundary)
            url = getattr(project, f"{slot}_url")
            platform = getattr(project, f"{slot}_platform")
            if metadata.platform != platform or input_url(url, platform, settings) != canonical:
                reject("EXTRACTION_SOURCE_IDENTITY_MISMATCH", boundary, claim, slot=slot)
            if session.get(ExtractionReceipt, (job.id, slot)) is not None:
                reject("EXTRACTION_RECEIPT_ALREADY_RECORDED", boundary, claim, slot=slot)
            partial = validated_metadata(dict(metadata.model_dump(mode="json"), **{METADATA_CAPTURE: metadata._capture}),
                                         canonical, platform, settings)
            origin = metadata._cache_origin
            if partial is None or (origin and not _valid_metadata_origin(session, origin, claim.user_id, partial, canonical, settings)):
                reject("METADATA_PREFLIGHT_REQUIRED", boundary, claim, slot=slot)
            partial.slot, partial.url = slot, url
            partial.transcript_source = "unavailable"
            partial.missing_fields = [*partial.missing_fields, "transcript"]
            previous = ContentItemRepository(session).get_model_by_slot(project_id, slot)
            replace_segments = previous is not None and previous.transcript_available
            reuse_origin = origin is not None and (previous is None or previous.id != origin[0])
            if previous is not None:
                EvidenceChunkRepository(session).replace(project_id, [])
            item, snapshot = _write_metadata(session, project_id, partial, slot, canonical)
            content_hash, metadata_hash, transcript_hash = _cache_hashes(VideoExtractionResult(metadata=partial))
            seal_snapshot(snapshot, partial, canonical, metadata_hash=metadata_hash)
            snapshot.raw_payload = dict(snapshot.raw_payload, metadata_checkpoint={
                "job_id": job.id, "reservation_id": claim.reservation_id, "generation": claim.generation,
                "origin": list(origin) if reuse_origin else None,
            })
            if replace_segments:
                TranscriptRepository(session).replace(project_id=project_id, content_item_id=item.id, slot=slot,
                                                      platform=platform, segments=[])
            ContentItemRepository(session).set_cache_identity(item.id, content_hash=content_hash,
                                                             metadata_hash=metadata_hash, transcript_hash=transcript_hash)
            check_live_deadline(session, job, claim, boundary)
    except ExecutionRejected:
        raise
    except Exception as exc:
        failure = Failure("EXTRACTION_PERSISTENCE_FAILED", "extraction", boundary,
                          "The extracted evidence could not be saved.", retryable=False, slot=slot)
        report_failure(logger, "extraction.metadata_checkpoint_failed", failure, exc,
                       project_id=project_id, job_id=claim.job_id, reservation_id=claim.reservation_id, slot=slot)
        raise OperationFailure(failure) from exc


def _valid_metadata_origin(session, origin, owner_id, metadata, canonical, settings):
    from app.extraction.cache import cached_metadata

    item = session.scalar(select(ContentItem).join(Project, Project.id == ContentItem.project_id).where(
        ContentItem.id == origin[0], Project.owner_user_id == owner_id,
        ContentItem.normalized_url == canonical, ContentItem.platform == metadata.platform,
    ).execution_options(populate_existing=True))
    if item is None:
        return False
    snapshot = MetadataRepository(session).latest_for_item(item.id)
    if snapshot is None or snapshot.id != origin[1]:
        return False
    candidate = _extraction_record(item, snapshot, [])
    if candidate is None:
        return False
    try:
        source = cached_metadata(candidate, canonical, item.platform, settings)
    except (KeyError, AttributeError, TypeError, ValueError):
        return False
    return source is not None and source._capture == metadata._capture


def metadata_preflight_snapshot(session, claim, slot, canonical, platform, settings):
    """Validate the exact execution-bound checkpoint under the caller's owner/job locks."""
    from app.extraction.cache import validated_metadata

    item = ContentItemRepository(session).get_model_by_slot(claim.project_id, slot)
    if item is None or (item.normalized_url, item.platform) != (canonical, platform):
        return None
    snapshot = MetadataRepository(session).latest_for_item(item.id)
    raw = snapshot.raw_payload if snapshot and snapshot.project_id == claim.project_id else None
    if not isinstance(raw, dict) or raw.get("cache_metadata_hash") != item.metadata_hash:
        return None
    checkpoint = raw.get("metadata_checkpoint")
    if not isinstance(checkpoint, dict) or (checkpoint.get("job_id"), checkpoint.get("reservation_id"),
            checkpoint.get("generation")) != (claim.job_id, claim.reservation_id, claim.generation):
        return None
    metadata = validated_metadata(raw, canonical, platform, settings)
    origin = checkpoint.get("origin")
    if metadata is None or (origin is not None and (not isinstance(origin, list) or len(origin) != 2
            or not _valid_metadata_origin(session, origin, claim.user_id, metadata, canonical, settings))):
        return None
    return snapshot.id


def persist_extraction_slot(
    project_id: str,
    slot: str,
    result: VideoExtractionResult,
    *,
    normalized_url: str | None,
    content_hash: str,
    metadata_hash: str,
    transcript_hash: str,
    reused_cache: bool,
) -> tuple[str, str]:
    """Commit source evidence and its receipt together, after external work has finished."""
    boundary = "source_snapshot"
    claim = require_execution(boundary, "extraction")
    if project_id != claim.project_id or slot not in SLOTS:
        reject("EXECUTION_OWNERSHIP_MISMATCH", boundary, claim, slot=slot)
    metadata = result.metadata
    stage = "source_lock"
    try:
        with database_session() as session:
            job, _ = fence(session, claim, boundary)
            project = lock_execution_project(session, claim, boundary)
            check_live_deadline(session, job, claim, boundary)
            if (metadata.slot, metadata.url, metadata.platform) != (
                slot, getattr(project, f"{slot}_url"), getattr(project, f"{slot}_platform"),
            ):
                reject("EXTRACTION_SOURCE_IDENTITY_MISMATCH", boundary, claim, slot=slot)
            if metadata.extraction_status not in {"ready", "partial"}:
                reject("EXTRACTION_SOURCE_NOT_ACCEPTED", boundary, claim, slot=slot)
            if session.get(ExtractionReceipt, (job.id, slot)) is not None:
                item, _ = verify_receipt(session, claim, project, slot, boundary)
                check_live_deadline(session, job, claim, boundary)
                return item.id, item.extraction_status
            content = ContentItemRepository(session)
            previous = content.get_model_by_slot(project_id, slot)
            if previous is not None and previous.content_hash != content_hash:
                stage = "source_revision_invalidation"
                EvidenceChunkRepository(session).replace(project_id, [])
            stage = "metadata_persistence"
            item, snapshot = _write_metadata(session, project_id, metadata, slot, normalized_url)
            if metadata._capture is not None:
                from app.extraction.cache import seal_snapshot
                seal_snapshot(snapshot, metadata, normalized_url, transcript_hash=transcript_hash, metadata_hash=metadata_hash)
            stage = "transcript_persistence"
            TranscriptRepository(session).replace(
                project_id=project_id, content_item_id=item.id, slot=slot,
                platform=item.platform, segments=result.transcript_segments,
            )
            stage = "evidence_flags"
            content.update_transcript_state(item.id, available=bool(result.transcript_segments),
                                            count=len(result.transcript_segments))
            stage = "cache_identity_persistence"
            content.set_cache_identity(item.id, content_hash=content_hash, metadata_hash=metadata_hash,
                                       transcript_hash=transcript_hash)
            stage = "receipt_persistence"
            fingerprint = source_fingerprint(session, item, snapshot)
            if not fingerprint:
                raise ValueError("Persisted evidence does not match the accepted transcript.")
            session.add(ExtractionReceipt(
                job_id=job.id, slot=slot, reservation_id=claim.reservation_id,
                snapshot_id=snapshot.id, execution_generation=claim.generation,
                source_fingerprint=fingerprint, reused_cache=reused_cache, created_at=database_now(session),
            ))
            session.flush()
            check_live_deadline(session, job, claim, boundary)
            saved = item.id, item.extraction_status
            stage = "source_commit"
        return saved
    except ExecutionRejected:
        raise
    except Exception as exc:
        failure = Failure("EXTRACTION_PERSISTENCE_FAILED", "extraction", stage,
                          "The extracted evidence could not be saved.", retryable=False, slot=slot)
        report_failure(logger, "extraction.source_transaction_failed", failure, exc,
                       project_id=project_id, job_id=claim.job_id, reservation_id=claim.reservation_id,
                       execution_generation=claim.generation, slot=slot)
        raise OperationFailure(failure) from exc


def get_cached_extraction(normalized_url: str) -> dict[str, Any] | None:
    with database_session() as session:
        return read_cached_extraction(session, normalized_url)


CACHE_CANDIDATE_LIMIT = 8


def read_extraction_candidates(session, normalized_url, platform, owner_id):
    latest = select(MetadataSnapshot.id).where(MetadataSnapshot.content_item_id == ContentItem.id).order_by(
        MetadataSnapshot.captured_at.desc(), MetadataSnapshot.id.desc(),
    ).correlate(ContentItem).limit(1).scalar_subquery()
    candidates = session.execute(select(ContentItem, MetadataSnapshot).select_from(ContentItem)
        .join(Project, Project.id == ContentItem.project_id).join(MetadataSnapshot, MetadataSnapshot.id == latest).where(
        Project.owner_user_id == owner_id, ContentItem.normalized_url == normalized_url,
        ContentItem.platform == platform, ContentItem.extraction_status.in_(("ready", "partial")),
        or_(ContentItem.metadata_hash.is_not(None), and_(ContentItem.transcript_available.is_(True),
                                                         ContentItem.transcript_hash.is_not(None))),
    ).order_by(MetadataSnapshot.captured_at.desc(), ContentItem.id.desc()).limit(CACHE_CANDIDATE_LIMIT)
      .execution_options(populate_existing=True)).all()
    if not candidates:
        return []
    ids = [item.id for item, _ in candidates]
    segments = {item_id: [] for item_id in ids}
    for row in session.scalars(select(StoredSegment).where(StoredSegment.content_item_id.in_(ids))
            .order_by(StoredSegment.segment_index, StoredSegment.id).execution_options(populate_existing=True)):
        segments[row.content_item_id].append(TranscriptRepository.to_record(row))
    return [_extraction_record(item, snapshot, segments[item.id]) for item, snapshot in candidates]


def read_cached_extraction(session, normalized_url: str) -> dict[str, Any] | None:
    item = ContentItemRepository(session).find_reusable_by_normalized_url(normalized_url)
    if item is None:
        return None
    snapshot = MetadataRepository(session).latest_for_item(item.id)
    return _extraction_record(item, snapshot, TranscriptRepository(session).list_for_content_item(item.id))


def _extraction_record(item, snapshot, segments):
    if snapshot is None or snapshot.project_id != item.project_id or not isinstance(snapshot.raw_payload, dict):
        return None
    from app.extraction.cache import METADATA_CAPTURE
    source_capture = snapshot.raw_payload.get(METADATA_CAPTURE)
    return {
        "source_project_id": item.project_id,
        "content_item_id": item.id,
        "snapshot_id": snapshot.id,
        "slot": item.slot,
        "platform": item.platform,
        "normalized_url": item.normalized_url,
        "content_hash": item.content_hash,
        "metadata_hash": item.metadata_hash,
        "transcript_hash": item.transcript_hash,
        "captured_at": source_capture.get("captured_at") if isinstance(source_capture, dict) else snapshot.captured_at.isoformat(),
        "metadata": dict(snapshot.raw_payload),
        "segments": segments,
    }


def update_content_cache_identity(
    content_item_id: str,
    *,
    content_hash: str,
    metadata_hash: str,
    transcript_hash: str,
) -> None:
    with database_session() as session:
        _fence_content_item(session, content_item_id, "cache_identity")
        ContentItemRepository(session).set_cache_identity(
            content_item_id,
            content_hash=content_hash,
            metadata_hash=metadata_hash,
            transcript_hash=transcript_hash,
        )


def update_content_cache_observation(
    content_item_id: str,
    *,
    extraction_cache_hit: bool | None = None,
    embedding_reused: bool | None = None,
) -> None:
    with database_session() as session:
        _fence_content_item(session, content_item_id, "cache_observation")
        ContentItemRepository(session).set_cache_observation(
            content_item_id,
            extraction_cache_hit=extraction_cache_hit,
            embedding_reused=embedding_reused,
        )


def update_project_embedding_observation(
    project_id: str,
    *,
    embedding_reused: bool,
) -> None:
    with database_session() as session:
        fence_write(session, project_id, "embedding_observation", "index")
        ContentItemRepository(session).set_project_embedding_observation(
            project_id,
            embedding_reused=embedding_reused,
        )


def _fence_content_item(session, content_item_id: str, boundary: str) -> None:
    claim = current_execution.get()
    if claim is not None:
        item = session.get(ContentItem, content_item_id, populate_existing=True)
        if item is None or item.project_id != claim.project_id:
            reject("EXECUTION_OWNERSHIP_MISMATCH", boundary, claim)
        fence_write(session, item.project_id, boundary, "extraction")


def get_video_by_project_platform(
    project_id: str, platform: str
) -> dict[str, Any] | None:
    with database_session() as session:
        content_repo = ContentItemRepository(session)
        metadata_repo = MetadataRepository(session)
        item = content_repo.get_model_by_platform(project_id, platform)
        if item is None:
            return None
        return metadata_repo.merge_record(
            content_repo.base_record(item), metadata_repo.latest_for_item(item.id)
        )


def get_video_by_project_slot(
    project_id: str, slot: str
) -> dict[str, Any] | None:
    with database_session() as session:
        content_repo = ContentItemRepository(session)
        metadata_repo = MetadataRepository(session)
        item = content_repo.get_model_by_slot(project_id, _content_slot(slot))
        if item is None:
            return None
        return metadata_repo.merge_record(
            content_repo.base_record(item), metadata_repo.latest_for_item(item.id)
        )


def list_video_records(project_id: str) -> list[dict[str, Any]]:
    with database_session() as session:
        content_repo = ContentItemRepository(session)
        metadata_repo = MetadataRepository(session)
        return [
            metadata_repo.merge_record(
                content_repo.base_record(item), metadata_repo.latest_for_item(item.id)
            )
            for item in content_repo.list_models(project_id)
        ]


def replace_transcript_segments(
    project_id: str,
    platform: str,
    video_id: str,
    segments: list[TranscriptSegment],
    slot: str | None = None,
) -> None:
    content_slot = _content_slot(slot or platform)
    with database_session() as session:
        fence_write(session, project_id, "transcript_persistence", "extraction")
        claim = current_execution.get()
        if claim is not None:
            item = session.get(ContentItem, video_id, populate_existing=True)
            if item is None or (item.project_id, item.slot, item.platform) != (project_id, content_slot, platform):
                reject("EXECUTION_OWNERSHIP_MISMATCH", "transcript_persistence", claim)
        TranscriptRepository(session).replace(
            project_id=project_id,
            content_item_id=video_id,
            slot=content_slot,
            platform=platform,
            segments=segments,
        )
        ContentItemRepository(session).update_transcript_state(
            video_id,
            available=bool(segments),
            count=len(segments),
        )


def get_transcript_preview(
    project_id: str,
    platform: str,
    limit: int = 10,
    slot: str | None = None,
) -> dict[str, Any] | None:
    if platform not in {"youtube", "instagram", "facebook"}:
        raise ValueError("Platform must be youtube, instagram, or facebook.")
    video = (
        get_video_by_project_slot(project_id, slot)
        if slot
        else get_video_by_project_platform(project_id, platform)
    )
    if video is None:
        return None
    with database_session() as session:
        records = TranscriptRepository(session).list(
            project_id=project_id,
            slot=str(video["slot"]),
            limit=limit,
        )
    return {
        "project_id": project_id,
        "slot": video["slot"],
        "platform": video["platform"],
        "transcript_available": video["transcript_available"],
        "transcript_segment_count": video["transcript_segment_count"],
        "transcript_language": video["transcript_language"],
        "detected_language": video["detected_language"],
        "language_confidence": video["language_confidence"],
        "transcript_source": video["transcript_source"],
        "transcript_source_note": video["transcript_source_note"],
        "transcript_evidence": video.get("transcript_evidence", {}),
        "segments": [
            TranscriptSegment(
                segment_index=record["segment_index"],
                start_time=record["start_time"],
                end_time=record["end_time"],
                text=record["text"],
            )
            for record in records
        ],
    }


def get_transcript_segments(
    project_id: str,
    platform: str,
    slot: str | None = None,
) -> list[dict[str, Any]]:
    content_slot = slot
    if content_slot is None:
        video = get_video_by_project_platform(project_id, platform)
        content_slot = str(video["slot"]) if video else platform
    with database_session() as session:
        return TranscriptRepository(session).list(
            project_id=project_id,
            slot=_content_slot(content_slot),
        )


def replace_rag_chunks(project_id: str, chunks: list[RagChunk]) -> None:
    with database_session() as session:
        job = fence_write(session, project_id, "chunk_persistence")
        claim = current_execution.get()
        if claim is not None and any(chunk.qdrant_point_id is not None for chunk in chunks):
            reject("EXECUTION_PUBLICATION_MISMATCH", "chunk_persistence", claim)
        session.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
        if job is not None:
            check_live_deadline(session, job, claim, "chunk_persistence")
        EvidenceChunkRepository(session).replace(project_id, chunks)


def publish_rag_index(
    project_id: str, chunks: list[RagChunk], expected_records: list[dict[str, Any]],
) -> bool:
    """Compare and publish all verified links under the project's SQL lock."""
    with database_session() as session:
        job = fence_write(session, project_id, "sql_index_publication", "index")
        claim = current_execution.get()
        if claim is None and any(getattr(chunk, "publication_id", None) for chunk in chunks):
            reject("EXECUTION_CONTEXT_REQUIRED", "sql_index_publication")
        if claim is not None and any(
            chunk.project_id != project_id or getattr(chunk, "publication_id", None) != claim.publication_id
            for chunk in chunks
        ):
            reject("EXECUTION_PUBLICATION_MISMATCH", "sql_index_publication", claim)
        project = (
            lock_execution_project(session, claim, "sql_index_publication") if claim is not None
            else session.get(Project, project_id, with_for_update=True, populate_existing=True)
        )
        repository = EvidenceChunkRepository(session)
        if project is None or repository.list(project_id) != expected_records:
            return False
        if job is not None:
            accepted = verify_receipts(session, claim, project, "sql_index_publication")
            check_live_deadline(session, job, claim, "sql_index_publication")
        repository.replace(project_id, chunks)
        if job is not None:
            job.index_publication_digest = verified_publication_digest(session, claim, accepted, "sql_index_publication")
            check_live_deadline(session, job, claim, "sql_index_publication")
        return True


def verify_index_extraction(project_id: str) -> None:
    claim = current_execution.get()
    if claim is not None:
        boundary = "index_snapshot"
        with database_session() as session:
            job = fence_write(session, project_id, boundary, "index")
            project = lock_execution_project(session, claim, boundary)
            verify_receipts(session, claim, project, boundary)
            check_live_deadline(session, job, claim, boundary)


def get_rag_chunks(
    project_id: str, platform: str | None = None
) -> list[dict[str, Any]]:
    if platform is not None and platform not in {"youtube", "instagram", "facebook"}:
        raise ValueError("Platform must be youtube, instagram, or facebook.")
    with database_session() as session:
        return EvidenceChunkRepository(session).list(project_id, platform)


def update_rag_chunk_qdrant_point_id(
    chunk_id: str, qdrant_point_id: str
) -> None:
    claim = current_execution.get()
    if claim is not None:
        reject("EXECUTION_PUBLICATION_MISMATCH", "single_index_link", claim)
    with database_session() as session:
        EvidenceChunkRepository(session).update_qdrant_point_id(
            chunk_id, qdrant_point_id
        )


def get_reusable_qdrant_point_ids(
    embedding_hashes: list[str],
) -> dict[str, str]:
    with database_session() as session:
        return EvidenceChunkRepository(session).reusable_point_ids(embedding_hashes)


def create_chat_session(
    project_id: str, session_id: str | None = None
) -> dict[str, Any]:
    with database_session() as session:
        return ChatRepository(session).create_session(project_id, session_id)


def get_chat_session(
    project_id: str, session_id: str
) -> dict[str, Any] | None:
    with database_session() as session:
        return ChatRepository(session).get_session(project_id, session_id)


def save_chat_message(
    project_id: str, session_id: str, role: str, content: str
) -> dict[str, Any]:
    with database_session() as session:
        return ChatRepository(session).save_message(
            project_id, session_id, role, content
        )


def get_chat_messages(
    project_id: str, session_id: str, limit: int = 20
) -> list[dict[str, Any]]:
    with database_session() as session:
        return ChatRepository(session).list_messages(project_id, session_id, limit)


def delete_chat_session(project_id: str, session_id: str) -> None:
    with database_session() as session:
        ChatRepository(session).delete_session(project_id, session_id)


def save_chat_citations(
    message_id: str,
    project_id: str,
    session_id: str,
    citations: list[dict[str, Any]],
) -> None:
    with database_session() as session:
        ChatRepository(session).save_citations(
            message_id=message_id,
            project_id=project_id,
            session_id=session_id,
            citations=citations,
        )


def upsert_metric_source_record(**kwargs: Any) -> dict[str, Any]:
    with database_session() as session:
        fence_write(session, kwargs["project_id"], "metric_source_persistence", "extraction")
        return MetricSourceRepository(session).upsert(**kwargs)


def get_metric_source_record(
    project_id: str, record_id: str
) -> dict[str, Any] | None:
    with database_session() as session:
        return MetricSourceRepository(session).get(project_id, record_id)


def list_metric_source_records(project_id: str) -> list[dict[str, Any]]:
    with database_session() as session:
        return MetricSourceRepository(session).list(project_id)


def get_latest_metric_source(
    project_id: str,
    source_platform: str,
    metric_scope: str,
    source_method: str | None = None,
) -> dict[str, Any] | None:
    with database_session() as session:
        model = MetricSourceRepository(session).latest(
            project_id=project_id,
            source_platform=source_platform,
            metric_scope=metric_scope,
            source_method=source_method,
        )
        return MetricSourceRepository.to_record(model) if model is not None else None


def delete_metric_source_record(project_id: str, record_id: str) -> None:
    with database_session() as session:
        MetricSourceRepository(session).delete(project_id, record_id)


def get_project_detail_record(project_id: str) -> dict[str, Any] | None:
    project = get_project_record(project_id)
    if project is None:
        return None
    content_items = list_video_records(project_id)
    project["content_items"] = content_items
    project["youtube"] = next(
        (item for item in content_items if item["platform"] == "youtube"), None
    )
    project["instagram"] = next(
        (item for item in content_items if item["platform"] == "instagram"), None
    )
    return project


def _content_slot(value: str) -> str:
    if value in {"content_1", "content_2"}:
        return value
    if value == "youtube":
        return "content_1"
    if value in {"instagram", "facebook"}:
        return "content_2"
    raise ValueError("Content slot must be content_1 or content_2.")

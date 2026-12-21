from datetime import UTC, datetime
import logging
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from fastapi import HTTPException, status

from app.extractors.facebook_extractor import extract_facebook_content
from app.extractors.instagram_extractor import extract_instagram_video
from app.extractors.youtube_extractor import extract_youtube_video
from app.core.config import get_settings
from app.services.execution_authority import ExecutionRejected, current_execution
from app.core.failures import Failure, OperationFailure
from app.core.logging import report_failure
from app.db.session import database_session
from app.services.analysis_lifecycle import WorkspaceVisibility, list_workspace
from app.services.evidence_quality import validate_extraction, has_usable_analysis_evidence
from app.models.project import (
    MetadataAvailabilityItem,
    MetadataAvailabilityResponse,
    ProjectCreateRequest,
    ProjectCreateResponse,
    ProjectDetailResponse,
    ProjectListResponse,
    ProjectRecord,
)
from app.models.rag import ChunkBuildResponse, RagChunk
from app.models.video import (
    TranscriptPreviewResponse,
    VideoExtractionResult,
    VideoMetadata,
)
from app.rag.chunk_builder import build_project_chunks
from app.services.metric_source_service import ensure_public_metric_records
from app.services.hash_service import (
    hash_content,
    hash_metadata,
    hash_transcript,
)
from app.services.storage_compat_service import (
    create_project_record,
    get_cached_extraction,
    get_project_detail_record,
    get_project_record,
    get_rag_chunks,
    get_transcript_preview,
    get_video_by_project_slot,
    list_video_records,
    replace_rag_chunks,
    replace_transcript_segments,
    update_project_status,
    update_content_cache_identity,
    update_content_cache_observation,
    upsert_video_metadata,
)
from app.services.url_normalization_service import (
    UnsupportedContentUrlError,
    normalize_content_url,
)
from app.services.platform_detection_service import (
    UnsupportedPlatformUrlError,
    detect_platform,
)


SUCCESSFUL_VIDEO_STATUSES = {"ready", "partial"}
logger = logging.getLogger(__name__)


def is_valid_youtube_url(url: str) -> bool:
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    path = parsed.path

    if parsed.scheme not in {"http", "https"}:
        return False

    if host in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        return path.startswith("/shorts/") or (
            path == "/watch" and bool(parse_qs(parsed.query).get("v"))
        )

    if host == "youtu.be":
        return bool(path.strip("/"))

    return False


def is_valid_instagram_url(url: str) -> bool:
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    path = parsed.path

    if parsed.scheme not in {"http", "https"}:
        return False

    if host not in {"instagram.com", "www.instagram.com"}:
        return False

    return path.startswith("/reel/") or path.startswith("/p/")


def create_project(payload: ProjectCreateRequest) -> ProjectCreateResponse:
    content_1_url = str(payload.content_1_url or "").strip()
    content_2_url = str(payload.content_2_url or "").strip()

    try:
        content_1_platform = detect_platform(content_1_url)
        content_2_platform = detect_platform(content_2_url)
    except UnsupportedPlatformUrlError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from None

    youtube_url = _legacy_platform_url(
        content_1_url=content_1_url,
        content_1_platform=content_1_platform,
        content_2_url=content_2_url,
        content_2_platform=content_2_platform,
        platform="youtube",
    )
    instagram_url = _legacy_platform_url(
        content_1_url=content_1_url,
        content_1_platform=content_1_platform,
        content_2_url=content_2_url,
        content_2_platform=content_2_platform,
        platform="instagram",
    )

    project_id = str(uuid4())
    create_project_record(
        project_id=project_id,
        youtube_url=youtube_url,
        instagram_url=instagram_url,
        content_1_url=content_1_url,
        content_2_url=content_2_url,
        content_1_platform=content_1_platform,
        content_2_platform=content_2_platform,
        status="created",
    )

    return ProjectCreateResponse(
        project_id=project_id,
        status="created",
        message="Project created successfully. Content extraction can now run.",
    )


def get_project(project_id: str) -> ProjectRecord:
    record = get_project_record(project_id)

    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found.",
        )

    return ProjectRecord(**record)


def get_project_detail(project_id: str) -> ProjectDetailResponse:
    record = get_project_detail_record(project_id)

    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found.",
        )

    return ProjectDetailResponse(**record)


def get_metadata_availability(project_id: str) -> MetadataAvailabilityResponse:
    if get_project_record(project_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found.",
        )

    items = [
        _metadata_availability_item(record)
        for record in list_video_records(project_id)
    ]

    return MetadataAvailabilityResponse(project_id=project_id, items=items)


def get_project_transcript_preview(
    project_id: str,
    platform: str | None = None,
    limit: int = 10,
    slot: str | None = None,
) -> TranscriptPreviewResponse:
    if platform is not None and platform not in {"youtube", "instagram", "facebook"}:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Platform must be youtube, instagram, or facebook.",
        )

    if platform is None and slot is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide a content slot or platform.",
        )

    if get_project_record(project_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found.",
        )

    preview = get_transcript_preview(
        project_id=project_id,
        platform=platform or "youtube",
        limit=limit,
        slot=slot,
    )

    if preview is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Transcript data not found for this platform.",
        )

    return TranscriptPreviewResponse(**preview)


def extract_project_videos(project_id: str, *, refresh_evidence: bool = False) -> ProjectDetailResponse:
    record = get_project_record(project_id)

    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found.",
        )

    update_project_status(project_id, "extracting")

    platform_statuses = []

    for slot in ("content_1", "content_2"):
        platform_statuses.append(
            _extract_and_store_platform(
                project_id=project_id,
                slot=slot,
                platform=str(record[f"{slot}_platform"]),
                url=str(record[f"{slot}_url"]),
                refresh_evidence=refresh_evidence,
            )
        )

    update_project_status(
        project_id,
        _project_status_from_video_statuses(platform_statuses),
    )
    _seed_metric_sources(project_id)

    return get_project_detail(project_id)


def extract_project_youtube(project_id: str) -> ProjectDetailResponse:
    return extract_project_videos(project_id)


def build_and_store_project_chunks(project_id: str) -> ChunkBuildResponse:
    if get_project_record(project_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found.",
        )

    chunks = build_project_chunks(project_id)
    replace_rag_chunks(project_id=project_id, chunks=chunks)

    return _chunk_build_response(project_id, chunks)


def get_project_chunks(
    project_id: str,
    platform: str | None = None,
) -> ChunkBuildResponse:
    if get_project_record(project_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found.",
        )

    try:
        chunk_records = get_rag_chunks(project_id=project_id, platform=platform)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from None

    chunks = [RagChunk(**record) for record in chunk_records]
    return _chunk_build_response(project_id, chunks)


def _extract_and_store_platform(
    project_id: str,
    slot: str,
    platform: str,
    url: str,
    refresh_evidence: bool = False,
) -> str:
    execution = current_execution.get()
    cache_plan = None
    if execution is not None:
        from app.extraction.cache import plan
        from app.extraction.policy import input_url
        from app.db.repositories import storage_repository
        settings = get_settings()
        normalized_url = input_url(url, platform, settings)
        if not refresh_evidence:
            with storage_repository.database_session() as session:
                cache_plan = plan(session, normalized_url, platform, settings)
    else:
        normalized_url = _normalized_cache_url(url)
    extraction_result = (cache_plan.complete if cache_plan is not None else
                         None if refresh_evidence else _cached_extraction_result(normalized_url))
    if extraction_result is not None and not _compatible_cached_extraction(extraction_result, platform, get_settings()):
        extraction_result = None
    cached_result_used = extraction_result is not None

    metadata_reused = transcript_reused = cached_result_used
    if extraction_result is not None:
        logger.info(
            "Content cache hit project_id=%s slot=%s platform=%s",
            project_id,
            slot,
            platform,
        )
        extraction_result.metadata.url = url
        extraction_result.metadata.platform = platform  # type: ignore[assignment]
    else:
        logger.info(
            "Content cache miss project_id=%s slot=%s platform=%s",
            project_id,
            slot,
            platform,
        )
        components = {}
        if cache_plan is not None and (cache_plan.metadata is not None or cache_plan.transcript is not None):
            components = {"cached_metadata": cache_plan.metadata, "cached_transcript": cache_plan.transcript}
        extraction_result = _extract_url(
            project_id=project_id,
            slot=slot,
            platform=platform,
            url=url,
            **components,
        )
        metadata_reused = cache_plan is not None and cache_plan.metadata is not None
        transcript_reused = bool(extraction_result.metadata.transcript_evidence.get("raw_cache_reused"))

    extraction_result = validate_extraction(extraction_result)
    extraction_result.metadata.transcript_evidence["raw_cache_reused"] = transcript_reused
    extraction_result.metadata.transcript_evidence["validated_cache_reused"] = (
        transcript_reused and extraction_result.metadata.transcript_evidence["status"] == "valid")
    if current_execution.get() is not None:
        metadata = extraction_result.metadata
        if not has_usable_analysis_evidence(metadata, {
            "views": metadata.views, "transcript_evidence": metadata.transcript_evidence,
        }):
            from app.extraction.policy import ExtractionSafetyError
            error = ExtractionSafetyError("The source has no qualifying transcript evidence or verified public views.")
            error.failure = Failure("INSUFFICIENT_SOURCE_EVIDENCE", "extraction", "evidence_validation",
                                    str(error), retryable=False, slot=slot)
            raise error
        from app.db.repositories.storage_repository import persist_extraction_slot
        extraction_result.metadata.slot = slot  # type: ignore[assignment]
        content_hash, metadata_hash, transcript_hash = _cache_hashes(extraction_result)
        try:
            item_id, extraction_status = persist_extraction_slot(
                project_id, slot, extraction_result, normalized_url=normalized_url,
                content_hash=content_hash, metadata_hash=metadata_hash, transcript_hash=transcript_hash,
                reused_cache=metadata_reused or transcript_reused,
            )
        except OperationFailure as exc:
            if not cached_result_used and extraction_result.metadata._capture is not None:
                report_failure(logger, "extraction.metadata_retained", exc.failure, level=logging.INFO,
                               project_id=project_id, slot=slot, platform=platform)
            raise
        _observe_extraction_cache(project_id, slot, platform, item_id, metadata_reused or transcript_reused)
        if cache_plan is not None:
            mode = ("full_hit" if metadata_reused and transcript_reused else "metadata_hit" if metadata_reused
                    else "transcript_hit" if transcript_reused else "miss")
            logger.info("Extraction cache evaluated", extra={"diagnostic_event": "extraction.cache_evaluated",
                "diagnostic_fields": {"project_id": project_id, "slot": slot, "platform": platform,
                    "cache_outcome": mode, "cache_candidates_rejected": cache_plan.rejected,
                    "older_cache_selected": cache_plan.older_selected,
                    "provider_requests_avoided": int(metadata_reused) + int(transcript_reused)}})
        return extraction_status

    stage = "source_revision_lookup"
    try:
        previous = get_video_by_project_slot(project_id, slot)
        if previous and (previous.get("transcript_evidence") or {}).get("revision") != extraction_result.metadata.transcript_evidence["revision"]:
            # Invalidate SQL evidence before changing transcripts. Remote orphan
            # vectors cannot be returned as current DB-backed evidence.
            stage = "source_revision_invalidation"
            replace_rag_chunks(project_id=project_id, chunks=[])
        extraction_result.metadata.slot = slot  # type: ignore[assignment]
        stage = "metadata_persistence"
        video_record = upsert_video_metadata(
            project_id=project_id,
            metadata=extraction_result.metadata,
            slot=slot,
            normalized_url=normalized_url,
        )
        stage = "transcript_persistence"
        replace_transcript_segments(
            project_id=project_id,
            platform=platform,
            video_id=str(video_record["id"]),
            segments=extraction_result.transcript_segments,
            slot=slot,
        )
        stage = "cache_identity_persistence"
        content_hash, metadata_hash, transcript_hash = _cache_hashes(
            extraction_result
        )
        update_content_cache_identity(
            str(video_record["id"]),
            content_hash=content_hash,
            metadata_hash=metadata_hash,
            transcript_hash=transcript_hash,
        )
        _observe_extraction_cache(project_id, slot, platform, str(video_record["id"]), cached_result_used)
    except ExecutionRejected:
        raise
    except Exception as exc:
        report_failure(logger, "extraction.persistence_failed", Failure(
            "EXTRACTION_PERSISTENCE_FAILED", "extraction", stage, "The extracted evidence could not be saved."),
            exc, project_id=project_id, slot=slot, platform=platform)
        return "failed"

    return extraction_result.metadata.extraction_status


def _observe_extraction_cache(project_id, slot, platform, item_id, cache_hit):
    try:
        update_content_cache_observation(item_id, extraction_cache_hit=cache_hit)
    except ExecutionRejected:
        raise
    except Exception as exc:
        report_failure(logger, "extraction.cache_observation_failed", Failure(
            "CACHE_TELEMETRY_FAILED", "extraction", "cache_observation",
            "Optional extraction cache telemetry could not be recorded."),
            exc, level=logging.WARNING, project_id=project_id, slot=slot, platform=platform)


def _normalized_cache_url(url: str) -> str | None:
    try:
        if urlparse(url).hostname in {"facebook.com","www.facebook.com","m.facebook.com"}:
            from app.extraction.policy import input_url
            return input_url(url,"facebook",get_settings())
        return normalize_content_url(url)
    except UnsupportedContentUrlError:
        return None


def _cached_extraction_result(
    normalized_url: str | None,
) -> VideoExtractionResult | None:
    if normalized_url is None:
        return None
    return _validate_cached_extraction(
        get_cached_extraction(normalized_url), normalized_url, get_settings(),
        require_source_identity=current_execution.get() is not None,
    )


def has_reusable_extraction(session, normalized_url: str, platform: str, settings) -> bool:
    """Check owned SQL evidence with the same validation used by bounded extraction."""
    from app.extraction.cache import plan
    return plan(session, normalized_url, platform, settings).complete is not None


def _compatible_cached_extraction(result, platform: str, settings) -> bool:
    from app.extraction.bounded_provider import compatible_cache
    from app.extraction.policy import ExtractionSafetyError

    if result is None or result.metadata.platform != platform:
        return False
    try:
        return compatible_cache(result, settings)
    except ExtractionSafetyError:
        return False


def _validate_cached_extraction(cached, normalized_url, settings, *, require_source_identity, log_invalid=True):
    if cached is None:
        return None
    try:
        metadata = VideoMetadata.model_validate(cached["metadata"])
        stored_evidence = metadata.transcript_evidence
        captured = stored_evidence.get("extracted_at") or cached.get("captured_at")
        if captured:
            captured_time = datetime.fromisoformat(str(captured).replace("Z", "+00:00"))
            if captured_time.tzinfo is None:
                captured_time = captured_time.replace(tzinfo=UTC)
            age = (datetime.now(UTC) - captured_time).total_seconds()
            if age < 0 or age > settings.evidence_cache_max_age_seconds:
                return None
        if stored_evidence.get("status") in {"invalid", "unavailable"}:
            return None
        result = VideoExtractionResult(
            metadata=metadata,
            transcript_segments=[
                {
                    "segment_index": segment["segment_index"],
                    "start_time": segment.get("start_time"),
                    "end_time": segment.get("end_time"),
                    "text": segment["text"],
                }
                for segment in cached["segments"]
            ],
        )
        if not result.transcript_segments:
            return None
        content_hash, metadata_hash, transcript_hash = _cache_hashes(result)
        legacy_payload = result.metadata.model_dump(mode="json", exclude={"slot", "url", "transcript_available", "transcript_segment_count", "transcript_language", "detected_language", "language_confidence", "transcript_source", "transcript_source_note", "transcript_evidence"})
        legacy_metadata = hash_metadata(legacy_payload)
        legacy_hash = hash_content(metadata_hash=legacy_metadata, transcript_hash=transcript_hash)
        legacy_valid = not stored_evidence and cached.get("metadata_hash") == legacy_metadata and cached.get("content_hash") == legacy_hash and cached.get("transcript_hash") == transcript_hash
        if not legacy_valid and (
            cached.get("content_hash") != content_hash
            or cached.get("metadata_hash") != metadata_hash
            or cached.get("transcript_hash") != transcript_hash
        ):
            if log_invalid:
                logger.warning("Content cache entry failed hash validation content_item_id=%s", cached.get("content_item_id"))
            return None
        result = validate_extraction(result)
        if require_source_identity and (
            cached.get("normalized_url") != normalized_url
            or _normalized_cache_url(result.metadata.url) != normalized_url
            or (stored_evidence and stored_evidence.get("revision") != result.metadata.transcript_evidence["revision"])
        ):
            return None
        if result.metadata.transcript_evidence["status"] in {"invalid", "unavailable"}:
            return None
        if not captured:
            result.metadata.transcript_evidence["cache_age_unknown"] = True
            result.metadata.transcript_evidence["extracted_at"] = None
        elif require_source_identity:
            result.metadata.transcript_evidence["extracted_at"] = captured
        return result
    except (KeyError, TypeError, ValueError):
        if log_invalid:
            logger.warning("Content cache entry could not be validated.")
        return None


def _cache_hashes(result: VideoExtractionResult) -> tuple[str, str, str]:
    metadata_payload = result.metadata.model_dump(
        mode="json",
        exclude={
            "slot",
            "url",
            "transcript_available",
            "transcript_segment_count",
            "transcript_evidence",
        },
    )
    evidence = result.metadata.transcript_evidence
    if evidence:
        metadata_payload["transcript_evidence"] = {
            k: v for k, v in evidence.items()
            if k not in {"validated_at", "raw_cache_reused", "validated_cache_reused"}}
    metadata_digest = hash_metadata(metadata_payload)
    transcript_digest = hash_transcript(
        [segment.model_dump(mode="json") for segment in result.transcript_segments]
    )
    return (
        hash_content(
            metadata_hash=metadata_digest,
            transcript_hash=transcript_digest,
        ),
        metadata_digest,
        transcript_digest,
    )


def _is_successful_video(record: dict | None) -> bool:
    if record is None:
        return False

    if str(record.get("extraction_status")) != "ready":
        return False

    return bool(record.get("transcript_available"))


def _project_status_from_video_statuses(video_statuses: list[str]) -> str:
    if any(video_status in SUCCESSFUL_VIDEO_STATUSES for video_status in video_statuses):
        return "ready"

    return "failed"


def _metadata_availability_item(record: dict) -> MetadataAvailabilityItem:
    field_values = {
        "transcript": bool(record.get("transcript_available")),
        "views": record.get("views") is not None,
        "likes/reactions": (
            record.get("reactions") is not None
            if record.get("platform") == "facebook"
            else record.get("likes") is not None
        ),
        "comments": record.get("comments") is not None,
        "creator": bool(record.get("creator")),
        "follower_count/subscriber_count": (
            record.get("follower_count") is not None
            or record.get("subscriber_count") is not None
        ),
        "hashtags": bool(record.get("hashtags")),
        "upload_date": record.get("upload_date") is not None,
        "duration_seconds": record.get("duration_seconds") is not None,
    }
    available_fields = [
        field_name for field_name, is_available in field_values.items() if is_available
    ]
    missing_fields = [
        field_name
        for field_name, is_available in field_values.items()
        if not is_available
    ]
    completeness_score = round((len(available_fields) / len(field_values)) * 100, 2)

    return MetadataAvailabilityItem(
        slot=str(record.get("slot") or ""),
        platform=record["platform"],
        url=str(record.get("url") or ""),
        available_fields=available_fields,
        missing_fields=missing_fields,
        completeness_score=completeness_score,
        note=(
            "Confirmed public metrics are shown when extracted. Missing fields "
            "are unavailable and not estimated."
        ),
    )


def _chunk_build_response(
    project_id: str,
    chunks: list[RagChunk],
) -> ChunkBuildResponse:
    return ChunkBuildResponse(
        project_id=project_id,
        total_chunks=len(chunks),
        youtube_chunks=sum(1 for chunk in chunks if chunk.platform == "youtube"),
        instagram_chunks=sum(1 for chunk in chunks if chunk.platform == "instagram"),
        facebook_chunks=sum(1 for chunk in chunks if chunk.platform == "facebook"),
        chunks_by_platform=_chunk_counts_by_field(chunks, "platform"),
        chunks_by_slot=_chunk_counts_by_field(chunks, "slot"),
        chunks_by_source_type=_chunk_counts_by_field(chunks, "source_type"),
        content_chunk_counts=_content_chunk_counts(chunks),
        chunks=chunks,
    )


def _chunk_counts_by_field(
    chunks: list[RagChunk],
    field_name: str,
) -> dict[str, int]:
    counts: dict[str, int] = {}

    for chunk in chunks:
        value = getattr(chunk, field_name, None)

        if value is None:
            continue

        key = str(value)
        counts[key] = counts.get(key, 0) + 1

    return dict(sorted(counts.items()))


def _content_chunk_counts(chunks: list[RagChunk]) -> list[dict[str, object]]:
    counts: dict[tuple[str, str], int] = {}

    for chunk in chunks:
        slot = str(chunk.slot or "content")
        platform = str(chunk.platform)
        key = (slot, platform)
        counts[key] = counts.get(key, 0) + 1

    return [
        {
            "slot": slot,
            "label": _slot_label(slot),
            "platform": platform,
            "chunks": count,
        }
        for (slot, platform), count in sorted(
            counts.items(),
            key=lambda item: (_slot_sort_key(item[0][0]), item[0][1]),
        )
    ]


def _slot_label(slot: str) -> str:
    if slot == "content_1":
        return "Content 1"

    if slot == "content_2":
        return "Content 2"

    return "Content"


def _slot_sort_key(slot: str) -> int:
    if slot == "content_1":
        return 0

    if slot == "content_2":
        return 1

    return 2


def _extract_url(
    *,
    project_id: str,
    slot: str,
    platform: str,
    url: str,
    **components,
) -> VideoExtractionResult:
    from app.extraction.bounded_provider import extract
    return extract(project_id, slot, platform, url, **components)


def _failed_video_metadata(
    platform: str,
    url: str,
    message: str,
    slot: str | None = None,
) -> VideoMetadata:
    return VideoMetadata(
        slot=slot,  # type: ignore[arg-type]
        platform=platform,
        url=url,
        extraction_status="failed",
        error_message=_safe_error_message(message),
        transcript_available=False,
        transcript_segment_count=0,
        transcript_source="unavailable",
        transcript_source_note=(
            "Transcript unavailable because audio transcription failed or public media audio could not be extracted."
        ),
    )


def _safe_error_message(message: str) -> str:
    clean_message = message.strip().splitlines()[0] if message.strip() else ""
    return (clean_message or "Extraction failed.")[:200]


def _platform_display_name(platform: str) -> str:
    if platform == "youtube":
        return "YouTube"

    if platform == "instagram":
        return "Instagram"

    if platform == "facebook":
        return "Facebook"

    return "Platform"


def _legacy_platform_url(
    *,
    content_1_url: str,
    content_1_platform: str,
    content_2_url: str,
    content_2_platform: str,
    platform: str,
) -> str:
    if content_1_platform == platform:
        return content_1_url

    if content_2_platform == platform:
        return content_2_url

    return content_1_url if platform == "youtube" else content_2_url


def _seed_metric_sources(project_id: str) -> None:
    try:
        ensure_public_metric_records(project_id)
    except ExecutionRejected:
        raise
    except Exception:
        return


def list_projects(limit: int = 20, offset: int = 0, visibility: WorkspaceVisibility = "active") -> ProjectListResponse:
    with database_session() as session:
        return ProjectListResponse(projects=list_workspace(session, limit=limit, offset=offset, visibility=visibility))

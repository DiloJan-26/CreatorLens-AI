import json
import hashlib
import re
import uuid
from typing import Any

from app.core.config import get_settings
from app.rag.index_compatibility import TRANSCRIPT_MAX_CHARS, TRANSCRIPT_MIN_CHARS
from app.models.video import VideoExtractionResult, VideoMetadata, TranscriptSegment
from app.services.embedding_service import EmbeddingInputError, EmbeddingTokenBudget, get_embedding_token_budget
from app.services.evidence_quality import validate_extraction
from app.services.evidence_window import select_evidence_window
from app.models.rag import RagChunk, RagPlatform, RagSourceType
from app.services.hash_service import hash_chunk, hash_embedding
from app.services.metric_source_service import MetricRecordNotFoundError, MetricValidationError, get_metric_summary
from app.services.execution_authority import ExecutionRejected
from app.services.storage_compat_service import (
    get_project_detail_record,
    get_transcript_segments,
)



def build_project_chunks(project_id: str) -> list[RagChunk]:
    project = get_project_detail_record(project_id)

    if project is None:
        raise ValueError("Project not found.")

    chunks: list[RagChunk] = []

    for metadata in project.get("content_items", []):
        if not isinstance(metadata, dict):
            continue

        platform = metadata.get("platform")
        slot = metadata.get("slot")

        if platform not in {"youtube", "instagram", "facebook"}:
            continue

        transcript_segments = get_transcript_segments(
            project_id=project_id,
            platform=platform,
            slot=slot,
        )
        chunks.extend(
            _build_platform_chunks(
                project_id=project_id,
                slot=slot,
                platform=platform,
                metadata=metadata,
                transcript_segments=transcript_segments,
            )
        )

    return chunks


def _build_platform_chunks(
    project_id: str,
    slot: str | None,
    platform: RagPlatform,
    metadata: dict[str, Any],
    transcript_segments: list[dict[str, Any]],
) -> list[RagChunk]:
    checked = validate_extraction(VideoExtractionResult(metadata=VideoMetadata.model_validate(metadata),
        transcript_segments=[TranscriptSegment.model_validate(s) for s in transcript_segments]))
    metadata = {**metadata, **checked.metadata.model_dump(mode="json")}
    transcript_segments = [s.model_dump(mode="json") for s in checked.transcript_segments]
    revision = checked.metadata.transcript_evidence["revision"]
    metadata["verbal_hook_window"] = select_evidence_window(transcript_segments).describe()
    budget = get_embedding_token_budget()
    chunks: list[RagChunk] = []
    content_id = (
        _optional_text(metadata.get("content_id"))
        or _optional_text(metadata.get("id"))
    )

    def append_chunk(source_type, source_label, text, start_time=None, end_time=None):
        chunks.append(_make_chunk(
            project_id=project_id,
            content_id=content_id,
            evidence_revision=revision,
            slot=slot,
            platform=platform,
            source_type=source_type,
            chunk_index=len(chunks),
            start_time=start_time,
            end_time=end_time,
            title=_optional_text(metadata.get("title")),
            creator=_optional_text(metadata.get("creator")),
            text=text,
            citation_label=_citation_label(slot, platform, source_label, start_time, end_time),
        ))

    def append_text(source_type, source_label, text):
        parts = _split_token_text(text, budget)
        for index, part in enumerate(parts, start=1):
            label = source_label if len(parts) == 1 else f"{source_label} (part {index}/{len(parts)})"
            append_chunk(source_type, label, part)

    append_text("metadata", "metadata", _metadata_text(project_id, platform, metadata))
    description = description_passage(platform, metadata)
    if description:
        append_text("description", _description_label(platform), "".join(description))

    clean_segments = _clean_transcript_segments(transcript_segments)
    for source_type, segments in (("hook", _hook_segments(clean_segments)), ("transcript", clean_segments)):
        groups = _transcript_chunk_segments(segments, budget, character_targets=source_type == "transcript")
        for index, group in enumerate(groups, start=1):
            label = source_type
            fragment = group[0].get("part")
            if fragment:
                # A split excerpt inherits the authoritative segment's full range.
                label += f" (segment {group[0]['segment_index']}, part {fragment}, excerpt {index}, parent range)"
            elif source_type == "hook" and len(groups) > 1:
                label += f" (part {index}/{len(groups)})"
            start_time, end_time = _segment_time_range(group)
            append_chunk(source_type, label, _segments_text(group), start_time, end_time)

    return chunks


def _metadata_text(
    project_id: str,
    platform: RagPlatform,
    metadata: dict[str, Any],
) -> str:
    lines = [
        f"Platform: {_platform_label(platform)}",
        f"Content slot: {_slot_label(_optional_text(metadata.get('slot')))}",
        f"Title: {_display_value(metadata.get('title'))}",
        f"Creator: {_display_value(metadata.get('creator'))}",
        "Confirmed public metrics:",
        f"Views: {_display_number(metadata.get('views'))}",
        f"Likes: {_display_number(metadata.get('likes'))}",
        f"Reactions: {_display_number(metadata.get('reactions'))}",
        f"Comments: {_display_number(metadata.get('comments'))}",
        f"Shares: {_display_number(metadata.get('shares'))}",
        f"Engagement rate: {_display_percent(metadata.get('engagement_rate'))}",
        f"Follower count: {_display_number(metadata.get('follower_count'))}",
        f"Subscriber count: {_display_number(metadata.get('subscriber_count'))}",
        f"Duration seconds: {_display_number(metadata.get('duration_seconds'))}",
        f"Upload date: {_display_value(metadata.get('upload_date'))}",
        f"Hashtags: {_display_hashtags(metadata.get('hashtags'))}",
        f"Transcript language: {_language_label(metadata.get('detected_language') or metadata.get('transcript_language'))}",
        f"Transcript source: {_transcript_source_label(metadata.get('transcript_source'))}",
        f"Available fields: {_display_field_list(_available_fields(metadata))}",
        f"Missing fields: {_display_field_list(metadata.get('missing_fields'))}",
        f"Metric source note: {_display_value(metadata.get('metric_source_note'))}",
        f"Transcript source note: {_display_value(metadata.get('transcript_source_note'))}",
    ]
    evidence = metadata.get("transcript_evidence") or {}
    lines.append("Verbal hook window: " + json.dumps(metadata.get("verbal_hook_window"), ensure_ascii=False))
    lines.append("Transcript evidence quality: " + json.dumps({k: evidence.get(k) for k in ("policy_version", "status", "issues", "revision", "provenance", "coverage_ratio")}, ensure_ascii=False))
    metric_source_text = _metric_source_text(project_id, platform, metadata.get("slot"))

    if metric_source_text:
        lines.append(metric_source_text)

    return "\n".join(lines)


def description_passage(
    platform: RagPlatform, metadata: dict[str, Any],
) -> tuple[str, str, str] | None:
    """Return the exact indexed layout and identify the original description body."""
    description = _description_source_text(platform, metadata)
    if description is None:
        return None
    description_name = "Caption" if platform == "instagram" else "Description"
    prefix = (
        f"Content slot: {_slot_label(_optional_text(metadata.get('slot')))}\n"
        f"Platform: {_platform_label(platform)}\n"
        f"Title: {_display_value(metadata.get('title'))}\n"
        f"{description_name}: "
    )
    suffix = (
        f"\nTranscript language: {_language_label(metadata.get('detected_language') or metadata.get('transcript_language'))}"
        f"\nHashtags: {_display_hashtags(metadata.get('hashtags'))}"
    )
    return prefix, description, suffix


def _description_source_text(
    platform: RagPlatform,
    metadata: dict[str, Any],
) -> str | None:
    caption = _optional_text(metadata.get("caption"))
    description = _optional_text(metadata.get("description"))

    if platform == "instagram":
        return caption or description

    return description or caption


def _hook_fallback_text(metadata: dict[str, Any]) -> str | None:
    source_text = _optional_text(metadata.get("caption")) or _optional_text(
        metadata.get("description")
    )

    if source_text is None:
        return None

    first_line = source_text.strip().splitlines()[0].strip()
    sentence_parts = first_line.replace("?", "?.").replace("!", "!.").split(".")

    for part in sentence_parts:
        text = part.strip()

        if text:
            return text[:420]

    return first_line[:420] if first_line else None


def _hook_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return select_evidence_window(segments).segments


def _split_token_text(text: str, budget: EmbeddingTokenBudget) -> list[str]:
    """Split an over-budget source into exact contiguous slices."""
    if budget.fits(text):
        return [text]

    target = min(384, budget.max_tokens)
    parts = []
    start = 0
    while start < len(text):
        # The window bounds tokenizer work per fragment. Token counts, not this
        # character bound, decide whether a slice can be embedded.
        first_token_char = re.compile(r"\s*").match(text, start).end()
        end = min(first_token_char + 2048, len(text))
        if budget.count(text[start:end]) > target:
            low, high = first_token_char, end
            while high - low > 1:
                mid = (low + high) // 2
                if budget.count(text[start:mid]) <= target:
                    low = mid
                else:
                    high = mid
            end = low
        if end == first_token_char:
            raise EmbeddingInputError("A source character cannot fit the embedding token budget.")
        if end < len(text):
            # Prefer line, sentence, or word boundaries near the chosen cut.
            # Always recheck the proposed cut because token counts can change
            # when a word is shortened.
            window = text[start:end]
            for pattern in (r"\n", r"(?<=[.!?])\s+", r"\s+"):
                cuts = list(re.finditer(pattern, window))
                if cuts:
                    cut = cuts[-1].end()
                    boundary = start + cut
                    if (boundary > first_token_char
                            and boundary >= first_token_char + (end - first_token_char) // 2
                            and budget.count(window[:cut]) <= target):
                        end = boundary
                        break
            end = re.compile(r"\s*").match(text, end).end()
        part = text[start:end]
        if not part.strip() or not budget.fits(part):
            raise EmbeddingInputError("Could not split a source into compatible embedding inputs.")
        parts.append(part)
        start = end
    return parts


def _transcript_chunk_segments(
    segments: list[dict[str, Any]],
    budget: EmbeddingTokenBudget,
    *,
    character_targets: bool = True,
) -> list[list[dict[str, Any]]]:
    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []

    for segment in segments:
        text = segment["text"]
        if not budget.fits(text):
            if current:
                chunks.append(current)
                current = []
            parts = _split_token_text(text, budget)
            chunks.extend([[{**segment, "text": part, "part": f"{index}/{len(parts)}"}]
                           for index, part in enumerate(parts, start=1)])
            continue

        proposed = _segments_text([*current, segment])
        char_boundary = (character_targets and len(proposed) > TRANSCRIPT_MAX_CHARS
                         and _segments_length(current) >= TRANSCRIPT_MIN_CHARS)
        if current and (char_boundary or not budget.fits(proposed)):
            chunks.append(current)
            last = current[-1:]
            use_overlap = (character_targets and len(current) > 1
                           and budget.count(last[0]["text"]) <= budget.max_tokens // 2
                           and budget.fits(_segments_text([*last, segment])))
            current = last if use_overlap else []
        current.append(segment)

    if current:
        chunks.append(current)

    return chunks


def _make_chunk(
    project_id: str,
    content_id: str | None,
    slot: str | None,
    platform: RagPlatform,
    source_type: RagSourceType,
    chunk_index: int,
    text: str,
    citation_label: str,
    start_time: float | None = None,
    end_time: float | None = None,
    title: str | None = None,
    creator: str | None = None,
    evidence_revision: str | None = None,
) -> RagChunk:
    settings = get_settings()
    content_hash = _content_hash(project_id, slot, platform, source_type, text + (evidence_revision or ""))
    chunk_hash = hash_chunk(text)
    embedding_hash = hash_embedding(
        chunk_hash=chunk_hash,
        model_name=settings.embedding_model_name,
        model_version=settings.embedding_model_version,
        evidence_revision=evidence_revision,
    )
    chunk_id = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"creatorlens:{project_id}:{slot}:{platform}:{source_type}:{chunk_index}:{content_hash}",
        )
    )

    return RagChunk(
        chunk_id=chunk_id,
        project_id=project_id,
        content_id=content_id,
        slot=slot,  # type: ignore[arg-type]
        platform=platform,
        source_type=source_type,
        chunk_index=chunk_index,
        start_time=start_time,
        end_time=end_time,
        title=title,
        creator=creator,
        text=text,
        content_hash=content_hash,
        evidence_revision=evidence_revision,
        chunk_hash=chunk_hash,
        embedding_hash=embedding_hash,
        citation_label=citation_label,
        qdrant_point_id=None,
        embedding_model_name=settings.embedding_model_name,
        embedding_model_version=settings.embedding_model_version,
    )


def _content_hash(
    project_id: str,
    slot: str | None,
    platform: RagPlatform,
    source_type: RagSourceType,
    text: str,
) -> str:
    raw_content = f"{project_id}|{slot}|{platform}|{source_type}|{text}"
    return hashlib.sha256(raw_content.encode("utf-8")).hexdigest()


def _citation_label(
    slot: str | None,
    platform: RagPlatform,
    source_label: str,
    start_time: float | None,
    end_time: float | None,
) -> str:
    label = f"{_slot_label(slot)} · {_platform_label(platform)} · {source_label}"

    if start_time is None or end_time is None:
        return label

    return f"{label} · {_format_seconds(start_time)}-{_format_seconds(end_time)}"


def _segment_time_range(segments: list[dict[str, Any]]) -> tuple[float | None, float | None]:
    if not segments:
        return None, None

    ranges = [(_as_float(s.get("start_time")), _as_float(s.get("end_time"))) for s in segments]
    if any(start is None or end is None for start, end in ranges):
        return None, None
    return min(start for start, _ in ranges), max(end for _, end in ranges)


def _clean_transcript_segments(
    segments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    clean_segments: list[dict[str, Any]] = []

    for segment in segments:
        text = _optional_text(segment.get("text"))

        if text is None:
            continue

        clean_segments.append(
            {
                "segment_index": segment.get("segment_index"),
                "start_time": _as_float(segment.get("start_time")),
                "end_time": _as_float(segment.get("end_time")),
                "text": segment["text"],
            }
        )

    return clean_segments


def _segments_text(segments: list[dict[str, Any]]) -> str:
    if len(segments) == 1 and segments[0].get("part"):
        return segments[0]["text"]
    return " ".join(str(segment["text"]).strip() for segment in segments).strip()


def _segments_length(segments: list[dict[str, Any]]) -> int:
    return len(_segments_text(segments))


def _metric_source_text(project_id: str, platform: RagPlatform, slot: str | None = None) -> str:
    try:
        summary = get_metric_summary(project_id)
    except ExecutionRejected:
        raise
    except (MetricRecordNotFoundError, MetricValidationError):
        return ""

    source_record = next(
        (
            record
            for record in summary.records
            if record.source_platform == platform and record.metric_scope == "native" and record.slot == slot
        ),
        None,
    )
    platform_status = _platform_status(summary, platform)
    lines = [
        "Metric Source Resolver:",
        f"{_platform_label(platform)} native completeness status: {platform_status}",
        f"Metric source slot: {slot or 'unresolved'}",
    ]

    if source_record is not None:
        lines.extend(
            [
                f"Metric source content ID: {source_record.content_item_id or 'unresolved'}",
                f"Metric source method: {source_record.source_method}",
                f"Metric source confidence: {source_record.confidence}",
                f"Verified followers: {_display_number(source_record.followers)}",
                f"Unavailable native fields: {_missing_record_fields(source_record)}",
            ]
        )

    if platform == "instagram":
        lines.extend(
            [
                f"Facebook cross-post status: {summary.facebook_crosspost_status}",
                f"Combined Meta engagement rate: {_display_percent(summary.combined_meta_engagement_rate)}",
                f"Combined Meta views: {_display_number(summary.combined_meta_views)}",
                f"Combined Meta interactions: {_display_number(summary.combined_meta_interactions)}",
            ]
        )

    lines.append("Rule: unavailable metrics must not be estimated.")

    return "\n".join(lines)


def _missing_record_fields(record: Any) -> str:
    missing_fields = [
        field_name
        for field_name in (
            "views",
            "likes",
            "reactions",
            "comments",
            "shares",
            "followers",
            "engagement_rate",
        )
        if getattr(record, field_name, None) is None
    ]

    return ", ".join(missing_fields) if missing_fields else "None"


def _platform_status(summary: Any, platform: RagPlatform) -> str:
    if platform == "youtube":
        return str(summary.youtube_status)

    if platform == "instagram":
        return str(summary.instagram_native_status)

    matching_record = next(
        (
            record
            for record in summary.records
            if record.source_platform == platform and record.metric_scope == "native"
        ),
        None,
    )

    if matching_record is None:
        return "unavailable"

    missing_fields = _missing_record_fields(matching_record)
    return "complete" if missing_fields == "None" else "partial"


def _available_fields(metadata: dict[str, Any]) -> list[str]:
    field_values = {
        "transcript": bool(metadata.get("transcript_available")),
        "views": metadata.get("views") is not None,
        "likes": metadata.get("likes") is not None,
        "reactions": metadata.get("reactions") is not None,
        "comments": metadata.get("comments") is not None,
        "shares": metadata.get("shares") is not None,
        "creator": _optional_text(metadata.get("creator")) is not None,
        "follower_count": metadata.get("follower_count") is not None,
        "subscriber_count": metadata.get("subscriber_count") is not None,
        "hashtags": bool(metadata.get("hashtags")),
        "upload_date": metadata.get("upload_date") is not None,
        "duration_seconds": metadata.get("duration_seconds") is not None,
        "engagement_rate": metadata.get("engagement_rate") is not None,
    }

    return [
        field_name
        for field_name, is_available in field_values.items()
        if is_available
    ]


def _display_field_list(value: Any) -> str:
    if not isinstance(value, list) or not value:
        return "Unavailable"

    fields = [
        str(item).replace("_", " ")
        for item in value
        if isinstance(item, str) and item.strip()
    ]

    return ", ".join(fields) if fields else "Unavailable"


def _platform_label(platform: RagPlatform) -> str:
    if platform == "youtube":
        return "YouTube"

    if platform == "instagram":
        return "Instagram"

    if platform == "facebook":
        return "Facebook"

    return platform


def _description_label(platform: RagPlatform) -> str:
    return "caption" if platform == "instagram" else "description"


def _slot_label(slot: str | None) -> str:
    if slot == "content_1":
        return "Content 1"

    if slot == "content_2":
        return "Content 2"

    return "Content"


def _display_value(value: Any) -> str:
    text = _optional_text(value)
    return text if text is not None else "Unavailable"


def _display_number(value: Any) -> str:
    if isinstance(value, bool):
        return "Unavailable"

    if isinstance(value, int):
        return f"{value:,}"

    if isinstance(value, float) and value.is_integer():
        return f"{int(value):,}"

    return "Unavailable"


def _display_percent(value: Any) -> str:
    if isinstance(value, bool):
        return "Unavailable"

    if isinstance(value, int | float):
        return f"{float(value):.2f}%"

    return "Unavailable"


def _display_hashtags(value: Any) -> str:
    if not isinstance(value, list):
        return "Unavailable"

    tags = [
        f"#{tag.strip().lstrip('#')}"
        for tag in value
        if isinstance(tag, str) and tag.strip()
    ]

    return ", ".join(tags) if tags else "Unavailable"


def _language_label(value: Any) -> str:
    language = _optional_text(value)

    if language is None:
        return "Unavailable"

    normalized = language.lower()

    if normalized.startswith("en"):
        return "English"

    if normalized.startswith("hi"):
        return "Hindi"

    if normalized.startswith("ta"):
        return "Tamil"

    if normalized in {"multi", "multilingual"}:
        return "Multilingual"

    return language


def _transcript_source_label(value: Any) -> str:
    source = _optional_text(value)

    if source == "platform_captions":
        return "Captions"

    if source == "deepgram_multilingual":
        return "Deepgram multilingual"

    if source == "apify_youtube_transcript":
        return "Apify YouTube transcript"

    if source == "unavailable":
        return "Unavailable"

    return source or "Unavailable"


def _optional_text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()

    return None


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None

    if isinstance(value, int | float):
        return float(value)

    return None


def _format_seconds(value: float) -> str:
    return f"{value:.2f}s"

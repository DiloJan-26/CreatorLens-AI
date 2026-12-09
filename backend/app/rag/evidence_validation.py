"""Validate candidate passages against the current project source snapshot."""

from functools import cached_property
from typing import Any

from app.rag.chunk_builder import description_passage
from app.services.evidence_quality import finite_time
from app.services.evidence_window import select_evidence_window


VERBAL_SOURCES = frozenset({"hook", "transcript"})
ANALYTICAL_SOURCES = VERBAL_SOURCES | {"description"}
SOURCE_BINDING_FIELDS = (
    "content_id", "slot", "platform", "source_type", "text", "evidence_revision",
    "start_time", "end_time", "citation_label",
)


def description_excerpt(
    text: str, source: tuple[str, str, str] | list[str] | None,
) -> str:
    """Return only the original description characters represented by this passage."""
    if not source or not text.strip():
        return ""
    prefix, body, suffix = source
    # A repeated phrase can also appear in a generated header. Search only
    # occurrences that overlap the authoritative description body.
    first_overlap = max(0, len(prefix) - len(text) + 1)
    offset = (prefix + body + suffix).find(text, first_overlap)
    if offset < 0:
        return ""
    start = max(0, offset - len(prefix))
    stop = max(0, offset + len(text) - len(prefix))
    return body[start:stop] if start < len(body) else ""


def valid_timing(source_type: str, start: Any, end: Any, duration: Any) -> bool:
    if start is None and end is None:
        return source_type != "hook"
    if source_type not in VERBAL_SOURCES:
        return False
    left, right, limit = finite_time(start), finite_time(end), finite_time(duration)
    return left is not None and right is not None and 0 <= left < right and (
        limit is None or limit <= 0 or right <= limit
    )


def usable_transcript_text(quality: dict[str, Any]) -> bool:
    """Extraction retains usable untimed text even when timing cannot be assessed."""
    return quality.get("status") in {"valid", "partial", "not_assessable"}


class SourceEvidence:
    """Prepare each authoritative source at most once for a retrieval request."""

    def __init__(self, item: dict[str, Any]) -> None:
        self.item = item

    @cached_property
    def description(self) -> tuple[str, str, str] | None:
        return description_passage(self.item["platform"], self.item)

    @cached_property
    def transcript(self) -> list[dict[str, Any]]:
        quality = self.item.get("transcript_evidence") or {}
        if self.item.get("transcript_available") is False or not usable_transcript_text(quality):
            return []
        rejected = {_segment_key(segment) for segment in quality.get("rejected_segments", [])}
        return [
            segment for segment in quality.get("raw_segments", [])
            if isinstance(segment.get("text"), str) and segment["text"].strip()
            and _segment_key(segment) not in rejected
        ]

    @cached_property
    def opening(self) -> list[dict[str, Any]]:
        return select_evidence_window(self.transcript).segments

    def lexical_text(self, record: dict[str, Any]) -> str | None:
        """Return attributable text, or None if this stored passage cannot be used."""
        text = record.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        kind = record.get("source_type")
        start, end = record.get("start_time"), record.get("end_time")
        if not valid_timing(kind, start, end, self.item.get("duration_seconds")):
            return None
        if kind == "description":
            return description_excerpt(text, self.description) or None
        if kind in VERBAL_SOURCES:
            segments = self.opening if kind == "hook" else self.transcript
            return text if _matches_verbal_span(text, start, end, segments) else None
        return None


def _segment_key(segment: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(segment.get(name) for name in ("segment_index", "start_time", "end_time", "text"))


def _matches_verbal_span(
    text: str, start: float | None, end: float | None, segments: list[dict[str, Any]],
) -> bool:
    for index, segment in enumerate(segments):
        limits = (segment.get("start_time"), segment.get("end_time"))
        original = segment["text"]
        if limits == (start, end) and text in original:
            return True  # Token-split excerpts retain the entire parent range.

        merged = original.strip()
        if not text.startswith(merged + " "):
            continue
        left, right = limits
        for following in segments[index + 1:]:
            merged += " " + following["text"].strip()
            next_left, next_right = following.get("start_time"), following.get("end_time")
            if left is None or right is None or next_left is None or next_right is None:
                left = right = None
            else:
                left, right = min(left, next_left), max(right, next_right)
            if merged == text:
                if (left, right) == (start, end):
                    return True
                break
            if not text.startswith(merged + " "):
                break
    return False

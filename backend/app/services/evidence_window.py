"""Shared verbal evidence windows. Whole text is never falsely time-clipped."""
from dataclasses import dataclass, field
import re
from typing import Any

from app.services.evidence_quality import finite_time

VERBAL_HOOK_SECONDS = 8.0
_QUOTED = re.compile(r'"[^"]*"|\u201c[^\u201d]*\u201d')
_SPOKEN_COUNTS = dict(zip("one two three four five six seven eight nine ten".split(), range(1, 11)))
_FIRST_TIME = re.compile(
    r"\bfirst\s+([1-9][0-9]{0,2}(?:\.[0-9]{1,2})?|one|two|three|four|five|six|seven|eight|nine|ten|few)\s+seconds?\b",
    re.I,
)
_TIMESTAMP_REQUEST = re.compile(
    r"\b(?:what (?:video )?time|which second|(?:give|include|show|provide|list|with|find)\b.{0,24}"
    r"\b(?:time[ -]?stamps?|time[ -]?codes?))\b", re.I,
)
_UNSUPPORTED_WINDOW = re.compile(
    r"\b(?:at|from|between|after|before)\s+(?:\d{1,3}:\d{2}(?::\d{2})?|\d+(?:\.\d+)?\s*"
    r"(?:(?:-|to|and)\s*\d+(?:\.\d+)?\s*)?(?:seconds?|minutes?)\b)", re.I,
)


@dataclass
class EvidenceWindow:
    segments: list[dict[str, Any]] = field(default_factory=list)
    boundary_ranges: list[tuple[float, float]] = field(default_factory=list)
    untimed_count: int = 0
    start: float = 0.0
    end: float = VERBAL_HOOK_SECONDS

    @property
    def text(self) -> str | None:
        return " ".join(str(s["text"]) for s in self.segments).strip() or None

    def describe(self) -> dict[str, Any]:
        return {"requested_start": self.start, "requested_end": self.end,
                "actual_ranges": [(s["start_time"], s["end_time"]) for s in self.segments],
                "excluded_boundary_ranges": self.boundary_ranges, "untimed_count": self.untimed_count,
                "status": "partial" if self.segments and (self.boundary_ranges or self.untimed_count)
                          else "valid" if self.segments else "not_assessable",
                "limitation": "Boundary-crossing or untimed speech excluded; word timing unavailable."
                              if self.boundary_ranges or self.untimed_count else None}


def select_evidence_window(segments: list[dict[str, Any]], *, start: float = 0.0,
                           end: float = VERBAL_HOOK_SECONDS) -> EvidenceWindow:
    if not 0 <= start < end or finite_time(end) is None:
        raise ValueError("Evidence window must have finite ordered nonnegative bounds.")
    window = EvidenceWindow(start=start, end=end)
    previous_end = start
    for segment in sorted(segments, key=lambda s: finite_time(s.get("start_time")) or 0.0):
        if not str(segment.get("text") or "").strip():
            continue
        left, right = finite_time(segment.get("start_time")), finite_time(segment.get("end_time"))
        if left is None or right is None:
            window.untimed_count += 1
            continue
        if left < 0 or right <= left or right <= start or left >= end:
            continue
        if left < start or right > end or left < previous_end:
            window.boundary_ranges.append((left, right))
            continue
        window.segments.append(segment)
        previous_end = right
    return window


def requested_verbal_window(query: str) -> float | None:
    """Return the explicit upper time boundary without changing the hook rubric."""
    match = _FIRST_TIME.search(_QUOTED.sub(" ", query))
    if not match:
        return None
    count = match[1].casefold()
    if count == "few":
        return VERBAL_HOOK_SECONDS
    return float(_SPOKEN_COUNTS[count]) if count in _SPOKEN_COUNTS else float(count)


def requires_verbal_timing(query: str) -> bool:
    """A timestamp request requires actual timed evidence even without a stated window."""
    return requested_verbal_window(query) is not None or bool(_TIMESTAMP_REQUEST.search(_QUOTED.sub(" ", query)))


def unsupported_verbal_window(query: str) -> bool:
    """Point and arbitrary interval requests require a separate window contract."""
    return _UNSUPPORTED_WINDOW.search(_QUOTED.sub(" ", query)) is not None

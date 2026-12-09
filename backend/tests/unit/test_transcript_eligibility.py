import pytest

from app.rag.evidence_validation import SourceEvidence
from app.services.evidence_quality import TranscriptSegment, assess_transcript


def source(*segments, available=True, provenance=None):
    models = [TranscriptSegment(segment_index=index, text=text, start_time=start, end_time=end)
              for index, (text, start, end) in enumerate(segments)]
    _, quality = assess_transcript(models, provenance=provenance)
    return SourceEvidence({"transcript_available": available, "transcript_evidence": quality})


def passage(text, start=None, end=None, kind="transcript"):
    return {"source_type": kind, "text": text, "start_time": start, "end_time": end}


def test_attributable_untimed_text_does_not_acquire_timestamps():
    evidence = source(("Use a notebook.", None, None), ("Write the new task.", None, None))
    assert evidence.item["transcript_evidence"]["status"] == "not_assessable"
    assert evidence.lexical_text(passage("Use a notebook. Write the new task.")) == "Use a notebook. Write the new task."
    assert evidence.lexical_text(passage("Use a notebook.", 0, 4)) is None
    assert evidence.lexical_text(passage("Invented advice.")) is None
    assert evidence.opening == []


def test_mixed_text_uses_verified_timing_only_for_opening():
    evidence = source(("A timed opening.", 0, 3), ("An untimed detail.", None, None))
    assert evidence.lexical_text(passage("An untimed detail.")) == "An untimed detail."
    assert evidence.lexical_text(passage("A timed opening.", 0, 3, "hook")) == "A timed opening."
    assert evidence.lexical_text(passage("An untimed detail.", 0, 3, "hook")) is None


@pytest.mark.parametrize("evidence", [
    source(("A removed track.", None, None), available=False),
    source(("Incorrect language.", None, None), provenance={"original_audio_language": "fr", "transcript_language": "en"}),
    source(("Invalid timing.", -2, 3)),
    source(),
])
def test_unavailable_and_invalid_text_cannot_be_attributed(evidence):
    assert not evidence.transcript

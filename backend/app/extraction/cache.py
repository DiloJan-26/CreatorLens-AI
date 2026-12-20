"""Component validation for owned, bounded extraction cache reads."""

from dataclasses import dataclass
from datetime import UTC, datetime
import math

from app.extraction.policy import (
    POLICY_VERSION, ExtractionSafetyError, checked_duration, input_url, source_key,
)
from app.models.video import TranscriptSegment, VideoExtractionResult, VideoMetadata
from app.services.evidence_quality import EVIDENCE_POLICY_VERSION, validate_extraction
from app.services.hash_service import hash_content, hash_payload, hash_transcript


METADATA_MAPPING_VERSION = "supadata-metadata-3"
METADATA_CAPTURE = "metadata_capture_v1"
TRANSCRIPT_CAPTURE = "transcript_capture_v1"
TRANSCRIPT_FIELDS = {
    "transcript_available", "transcript_segment_count", "transcript_language", "detected_language",
    "language_confidence", "transcript_evidence", "transcript_source", "transcript_source_note",
}
METADATA_PROVENANCE_FIELDS = {
    "provider", "extraction_policy", "metadata_mapping_version", "field_provenance",
    "metric_availability", "primary_metric_availability", "source_url_fingerprint",
}
TRANSCRIPT_OBSERVATIONS = {"validated_at", "raw_cache_reused", "validated_cache_reused"}


def _fresh(value, settings):
    captured = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if captured.tzinfo is None:
        captured = captured.replace(tzinfo=UTC)
    return 0 <= (datetime.now(UTC) - captured).total_seconds() <= settings.evidence_cache_max_age_seconds


def _policy_compatible(provenance, platform):
    policy = provenance.get("extraction_policy")
    return policy == POLICY_VERSION or (platform == "youtube" and policy == "bounded-native-1.0.0")


def _metadata_payload(raw):
    fields = set(VideoMetadata.model_fields) - TRANSCRIPT_FIELDS - {"slot", "url", "extraction_status", "error_message"}
    payload = {field: raw[field] for field in fields if field in raw}
    payload["missing_fields"] = [field for field in payload.get("missing_fields", []) if field != "transcript"]
    return payload


def capture_metadata(metadata, canonical, duration, provenance, *, captured_at=None):
    """Only the validated bounded adapter and verified legacy cache reads establish capture."""
    capture = {
        "captured_at": captured_at or datetime.now(UTC).isoformat(),
        "source": source_key("source", canonical), "duration": duration,
        "provenance": {k: v for k, v in provenance.items() if k in METADATA_PROVENANCE_FIELDS},
    }
    metadata._capture = dict(capture, digest=hash_payload({"capture": capture, "metadata": _metadata_payload(metadata.model_dump(mode="json"))}))


def validated_metadata(raw, canonical, platform, settings):
    capture = raw.get(METADATA_CAPTURE)
    if not isinstance(capture, dict):
        return None
    try:
        proof = {k: v for k, v in capture.items() if k != "digest"}
        provenance = proof["provenance"]
        payload = _metadata_payload(raw)
        if (raw["platform"] != platform or input_url(raw["url"], platform, settings) != canonical
                or proof["source"] != source_key("source", canonical) or not _fresh(proof["captured_at"], settings)
                or provenance.get("provider") not in ({"supadata", "youtube_data_api"} if platform == "youtube" else {"supadata"})
                or provenance.get("metadata_mapping_version") != METADATA_MAPPING_VERSION
                or provenance.get("source_url_fingerprint") != proof["source"]
                or not _policy_compatible(provenance, platform)
                or math.ceil(checked_duration(proof["duration"], settings)) != payload["duration_seconds"]
                or capture["digest"] != hash_payload({"capture": proof, "metadata": payload})):
            return None
        metadata = VideoMetadata.model_validate(dict(payload, url=raw["url"], slot=raw["slot"], extraction_status="partial"))
        metadata._capture = capture
        return metadata
    except (ExtractionSafetyError, KeyError, AttributeError, TypeError, ValueError, OverflowError):
        return None


def _transcript_payload(raw):
    payload = {k: raw[k] for k in TRANSCRIPT_FIELDS if k in raw}
    payload["transcript_evidence"] = {k: v for k, v in raw["transcript_evidence"].items() if k not in TRANSCRIPT_OBSERVATIONS}
    return payload


def seal_snapshot(snapshot, metadata, canonical, *, transcript_hash=None, metadata_hash=None):
    if metadata._capture is None:
        return
    raw = dict(snapshot.raw_payload, **{METADATA_CAPTURE: metadata._capture})
    if metadata_hash is not None:
        raw["cache_metadata_hash"] = metadata_hash
    if transcript_hash and metadata.transcript_available:
        proof = {"source": source_key("source", canonical), "duration": metadata.duration_seconds,
                 "segments": transcript_hash}
        raw[TRANSCRIPT_CAPTURE] = dict(proof, digest=hash_payload({"capture": proof, "transcript": _transcript_payload(raw)}))
    snapshot.raw_payload = raw


def cached_metadata(candidate, canonical, platform, settings):
    raw = candidate["metadata"]
    if METADATA_CAPTURE in raw:
        if not candidate["metadata_hash"] or raw.get("cache_metadata_hash") != candidate["metadata_hash"]:
            return None
        metadata = validated_metadata(raw, canonical, platform, settings)
    else:
        # Older bounded snapshots share a hash with their transcript envelope. Verify that
        # hash without trusting the actual stored segments or their availability.
        from app.services.project_service import _cache_hashes

        metadata = VideoMetadata.model_validate(raw)
        provenance = metadata.transcript_evidence.get("provenance") or {}
        captured = metadata.transcript_evidence.get("extracted_at")
        if not captured or _cache_hashes(VideoExtractionResult(metadata=metadata))[1] != candidate["metadata_hash"]:
            return None
        capture_metadata(metadata, canonical, metadata.duration_seconds, provenance, captured_at=captured)
        metadata = validated_metadata(dict(raw, **{METADATA_CAPTURE: metadata._capture}), canonical, platform, settings)
    if metadata is not None:
        metadata._cache_origin = (candidate["content_item_id"], candidate["snapshot_id"])
    return metadata


def _cached_transcript(candidate, canonical, platform, settings):
    from app.services.project_service import _validate_cached_extraction

    raw = candidate["metadata"]
    rows = candidate["segments"]
    if not rows or any((row["project_id"], row["slot"], row["platform"]) !=
                       (candidate["source_project_id"], candidate["slot"], platform) for row in rows):
        return None
    if TRANSCRIPT_CAPTURE not in raw:
        result = _validate_cached_extraction(candidate, canonical, settings, require_source_identity=True, log_invalid=False)
        if result is not None and _policy_compatible(result.metadata.transcript_evidence["provenance"], platform):
            provenance = result.metadata.transcript_evidence["provenance"]
            if (provenance.get("provider") != "supadata" or result.metadata.transcript_source != "supadata_platform_captions"
                    or provenance.get("source_url_fingerprint") != source_key("source", canonical)):
                return None
            checked_duration(result.metadata.duration_seconds, settings)
            return result
        return None
    seal = raw[TRANSCRIPT_CAPTURE]
    proof = {k: v for k, v in seal.items() if k != "digest"}
    segments = [TranscriptSegment.model_validate(row) for row in rows]
    evidence = raw["transcript_evidence"]
    provenance = evidence["provenance"]
    if (proof["source"] != source_key("source", canonical) or not _fresh(evidence["extracted_at"], settings)
            or evidence["policy_version"] != EVIDENCE_POLICY_VERSION or not _policy_compatible(provenance, platform)
            or raw["transcript_source"] != "supadata_platform_captions" or provenance.get("provider") != "supadata"
            or provenance.get("source_url_fingerprint") != proof["source"]
            or proof["segments"] != candidate["transcript_hash"]
            or proof["segments"] != hash_transcript([segment.model_dump(mode="json") for segment in segments])
            or seal["digest"] != hash_payload({"capture": proof, "transcript": _transcript_payload(raw)})):
        return None
    duration = checked_duration(proof["duration"], settings)
    metadata = VideoMetadata.model_validate(dict(_transcript_payload(raw), platform=platform, url=raw["url"],
                                                  duration_seconds=duration, extraction_status="ready"))
    result = validate_extraction(VideoExtractionResult(metadata=metadata, transcript_segments=segments))
    if (result.metadata.transcript_evidence["revision"] != evidence["revision"]
            or result.metadata.transcript_evidence["status"] not in {"valid", "partial"}
            or result.transcript_segments != segments):
        return None
    return result


def combine(metadata, transcript):
    """Reuse only captions that stay valid against the selected metadata's duration."""
    if transcript is None or transcript.metadata.duration_seconds != metadata.duration_seconds:
        return None
    exact_duration = metadata._capture["duration"] if metadata._capture else metadata.duration_seconds
    if any(segment.end_time is not None and segment.end_time > exact_duration + 0.25
           for segment in transcript.transcript_segments):
        return None
    combined = metadata.model_copy(deep=True)
    transcript_metadata = transcript.metadata.model_copy(deep=True)
    for name in TRANSCRIPT_FIELDS:
        setattr(combined, name, getattr(transcript_metadata, name))
    combined.missing_fields = [field for field in combined.missing_fields if field != "transcript"]
    if metadata._capture:
        metadata_fields = METADATA_PROVENANCE_FIELDS - {"provider", "extraction_policy", "source_url_fingerprint"}
        combined.transcript_evidence["provenance"].update({
            key: value for key, value in metadata._capture["provenance"].items() if key in metadata_fields
        })
    combined.extraction_status = "ready"
    result = validate_extraction(VideoExtractionResult(metadata=combined, transcript_segments=transcript.transcript_segments))
    return result if result.transcript_segments == transcript.transcript_segments else None


@dataclass
class CachePlan:
    complete: VideoExtractionResult | None = None
    metadata: VideoMetadata | None = None
    transcript: VideoExtractionResult | None = None
    rejected: int = 0
    older_selected: bool = False


def plan(session, canonical, platform, settings):
    from app.core.access import require_principal
    from app.db.repositories.storage_repository import read_extraction_candidates
    from app.services.project_service import _validate_cached_extraction

    result = CachePlan()
    owner = require_principal()
    metadata_candidates, transcript_candidates = [], []
    for index, candidate in enumerate(read_extraction_candidates(session, canonical, platform, owner.user_id)):
        meta = captions = complete = None
        try:
            if candidate is None or input_url(candidate["metadata"]["url"], platform, settings) != canonical:
                raise ValueError("Invalid cache source")
            raw = candidate["metadata"]
            if raw["platform"] != platform or raw["slot"] != candidate["slot"]:
                raise ValueError("Invalid cache slot")
            if METADATA_CAPTURE not in raw:
                complete = _validate_cached_extraction(candidate, canonical, settings, require_source_identity=True, log_invalid=False)
                if complete is not None:
                    checked_duration(complete.metadata.duration_seconds, settings)
                    if (not _policy_compatible(complete.metadata.transcript_evidence["provenance"], platform)
                            or any((row["project_id"], row["slot"], row["platform"]) !=
                                   (candidate["source_project_id"], candidate["slot"], platform) for row in candidate["segments"])):
                        complete = None
        except (ExtractionSafetyError, KeyError, AttributeError, TypeError, ValueError, OverflowError):
            result.rejected += 1
            continue
        try:
            meta = cached_metadata(candidate, canonical, platform, settings)
        except (ExtractionSafetyError, KeyError, AttributeError, TypeError, ValueError, OverflowError):
            pass
        try:
            captions = _cached_transcript(candidate, canonical, platform, settings)
        except (ExtractionSafetyError, KeyError, AttributeError, TypeError, ValueError, OverflowError):
            pass
        if complete is not None:
            if meta is not None:
                complete.metadata._capture = meta._capture
            result.complete = complete
        elif meta is not None and captions is not None:
            if candidate["content_hash"] != hash_content(metadata_hash=candidate["metadata_hash"], transcript_hash=candidate["transcript_hash"]):
                result.rejected += 1
                continue
            result.complete = combine(meta, captions)
        if result.complete is not None:
            result.older_selected |= index > 0
            return result
        if meta is None or captions is None:
            result.rejected += 1
        if meta is not None:
            metadata_candidates.append((index, meta))
        if captions is not None:
            transcript_candidates.append((index, captions))
    for metadata_index, metadata in metadata_candidates:
        for transcript_index, transcript in transcript_candidates:
            result.complete = combine(metadata, transcript)
            if result.complete is not None:
                result.older_selected = bool(metadata_index or transcript_index)
                return result
    if metadata_candidates:
        index, result.metadata = metadata_candidates[0]
        result.older_selected = bool(index)
    elif transcript_candidates:
        index, result.transcript = transcript_candidates[0]
        result.older_selected = bool(index)
    return result

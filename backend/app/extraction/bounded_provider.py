"""Synchronous native captions only: no media download, AI fallback or job polling."""
from app.core.config import setting_value
import json
import math
import logging
from dataclasses import replace
from datetime import UTC, datetime
import re
from decimal import Decimal, InvalidOperation
import time
import httpx
from app.core.config import get_settings
from app.core.failures import Failure, OperationFailure, classify_failure
from app.core.logging import report_failure
from app.extraction import accounting
from app.extraction.cache import METADATA_MAPPING_VERSION, capture_metadata, combine
from app.extraction.dispatch_limit import enforce_provider_rate
from app.extraction.policy import configuration, input_url, checked_duration, POLICY_VERSION, SUPPORTED_PLATFORMS, ExtractionSafetyError
from app.extractors.metadata_normalizer import normalize_metadata
from app.models.video import VideoExtractionResult
from app.services.evidence_quality import validate_extraction
from app.services.supadata_transcript_service import _segments_from_payload

BASE_URL = "https://api.supadata.ai/v1/"
logger = logging.getLogger(__name__)


def public_count(value):
    """Exact whole public counts only; absent, rounded and invalid values stay unknown."""
    if value is None or isinstance(value,bool) or not isinstance(value,(int,float,str)):
        return None
    if isinstance(value,str) and not re.fullmatch(r"[0-9]+(?:\.0+)?",value.strip()):
        return None
    try:
        number=Decimal(str(value).strip())
        return int(number) if number.is_finite() and 0<=number<=2**53-1 and number==number.to_integral_value() else None
    except (ValueError,InvalidOperation):
        return None


class SafePreSendFailure(ExtractionSafetyError):
    """Local connection-pool exhaustion before any request reached the provider."""


class ConfirmedProviderRejection(ExtractionSafetyError):
    """The provider refused the request and its response was durably recorded."""


class ProviderReconciliationWriteFailed(OperationFailure):
    """The provider outcome and the failed attempt to persist review both matter."""

    def __init__(self, failure, settlement_failure, settlement_error):
        super().__init__(failure)
        self.settlement_failure = settlement_failure
        self.settlement_error = settlement_error


def request(project_id, slot, url, platform, operation):
    settings = get_settings()
    try:
        configuration(settings)
        url = input_url(url, platform, settings)
        enforce_provider_rate(settings)
        identifier = accounting.begin_current(project_id, slot, url, platform, operation)
    except Exception as exc:
        failure = classify_failure(exc, Failure("EXTRACTION_ADMISSION_FAILED", "extraction",
                                               "provider_admission", "Extraction could not start."))
        exc.failure = replace(failure, operation=operation, slot=slot, provider="supadata",
                              dispatch="not_sent", response_received=False)
        raise
    endpoint = "metadata" if operation == "metadata" else "transcript"
    params = {"url": url}
    if operation == "native_transcript":
        params.update(mode="native", text="false")
        preferred = settings.transcript_language
        if preferred == "multi":
            preferred = next(iter(settings.transcript_fallback_language_list), None)
        if preferred:
            params["lang"] = preferred
    started = time.monotonic()
    provider_status = None
    stage = "provider_transport"
    try:
        # No SDK retries, redirects, cookies, remote media fetch or environment proxy.
        with httpx.Client(timeout=httpx.Timeout(settings.extraction_timeout_seconds,
                          connect=min(setting_value(settings, "http_connect_timeout_seconds"), settings.extraction_timeout_seconds)),
                          transport=httpx.HTTPTransport(retries=0), follow_redirects=False,
                          trust_env=False) as client:
            with client.stream("GET", BASE_URL + endpoint, params=params,
                               headers={"x-api-key": settings.supadata_api_key, "Accept-Encoding": "identity"}) as response:
                provider_status = response.status_code
                stage = "provider_response"
                if response.status_code in {400, 401, 402, 403, 404, 429}:
                    stage = "provider_settlement"
                    if not accounting.finish_current(identifier, "unavailable", response_status=response.status_code, latency_ms=round((time.monotonic()-started)*1000)):
                        raise ExtractionSafetyError("Late provider response requires reconciliation before evidence reuse.")
                    code = ("PROVIDER_ACCESS_DENIED" if provider_status in {401, 403}
                            else "PROVIDER_QUOTA_REJECTED" if provider_status in {402, 429}
                            else "PROVIDER_REJECTED")
                    failure = Failure(
                        code, "extraction", "provider_response", "The evidence provider rejected the request.",
                        dispatch="sent", response_received=True, outcome="rejected", retryable=False,
                        provider="supadata", provider_status=provider_status, slot=slot,
                        operation=operation, provider_operation_id=identifier)
                    report_failure(logger, "extraction.provider_rejected", failure, level=logging.WARNING,
                        project_id=project_id)
                    if operation == "metadata" or provider_status == 404:
                        return None
                    error = ConfirmedProviderRejection(failure.public_message)
                    error.failure = failure
                    raise error
                if response.status_code not in {200, 206} or response.headers.get("content-encoding", "identity") != "identity":
                    raise ExtractionSafetyError("Unexpected provider response; reconciliation required.")
                chunks, size = [], 0
                for chunk in response.iter_raw():
                    size += len(chunk)
                    if size > settings.extraction_max_response_bytes:
                        raise ExtractionSafetyError("Provider response exceeded the approved size bound.")
                    if time.monotonic() - started > settings.extraction_timeout_seconds:
                        raise httpx.ReadTimeout("Provider response exceeded the approved time bound.")
                    chunks.append(chunk)
                if time.monotonic() - started > settings.extraction_timeout_seconds:
                    raise httpx.ReadTimeout("Provider response exceeded the approved time bound.")
                payload = json.loads(b"".join(chunks))
                if not isinstance(payload, dict) or payload.get("jobId"):
                    raise ExtractionSafetyError("Unexpected or asynchronous provider outcome; no polling or paid replay.")
                if operation == "native_transcript":
                    content = payload.get("content")
                    if not isinstance(content, (list, str)) or (
                        isinstance(content, list) and content and not _segments_from_payload(payload)
                    ):
                        raise ExtractionSafetyError("Provider returned a malformed caption payload.")
                duration = None
                if operation == "metadata":
                    if payload.get("platform") != platform or payload.get("type") != "video" or input_url(payload.get("url"), platform, settings) != url:
                        raise ExtractionSafetyError("Provider metadata source identity mismatch.")
                    try:
                        duration = checked_duration((payload.get("media") or {}).get("duration"), settings)
                    except ExtractionSafetyError:
                        stage = "provider_settlement"
                        accounting.finish_current(identifier, "unavailable", response_status=response.status_code, latency_ms=round((time.monotonic()-started)*1000))
                        stage = "provider_response"
                        raise
                stage = "provider_settlement"
                if not accounting.finish_current(identifier, "completed", response_status=response.status_code, verified_duration=duration, latency_ms=round((time.monotonic()-started)*1000)):
                    raise ExtractionSafetyError("Late provider response requires reconciliation before evidence reuse.")
                return payload
    except ConfirmedProviderRejection:
        raise
    except httpx.PoolTimeout as exc:
        accounting.finish_current(identifier, "safe_failure", latency_ms=round((time.monotonic()-started)*1000))
        error = SafePreSendFailure("Local request pool unavailable before send.")
        error.failure = Failure("PROVIDER_PRE_SEND_FAILED", "extraction", "provider_transport", str(error),
                                dispatch="not_sent", response_received=False, retryable=True,
                                operation=operation, slot=slot, provider="supadata",
                                provider_operation_id=identifier)
        raise error from exc
    except BaseException as exc:
        if not isinstance(exc, Exception):
            code = "PROVIDER_INTERRUPTED"
        elif stage == "provider_settlement":
            code = "PROVIDER_SETTLEMENT_FAILED"
        elif isinstance(exc, httpx.TimeoutException):
            code = "PROVIDER_TIMEOUT"
        elif isinstance(exc, httpx.TransportError):
            code = "PROVIDER_TRANSPORT_FAILED"
        else:
            code = "PROVIDER_RESPONSE_INVALID"
        failure = Failure(
            code, "extraction", stage, "Provider outcome requires reconciliation; no automatic paid retry.",
            dispatch="sent" if provider_status is not None else "unknown",
            response_received=provider_status is not None, outcome="unknown",
            retryable=False, reconciliation=True, operation=operation, slot=slot, provider="supadata",
            provider_operation_id=identifier, provider_status=provider_status,
        )
        # Record the cause before the reconciliation transaction can fail.
        report_failure(logger, "extraction.primary_failure", failure, exc,
                       level=logging.WARNING, project_id=project_id)
        try:
            accounting.finish_current(identifier, "needs_reconciliation", latency_ms=round((time.monotonic()-started)*1000))
        except BaseException as settlement_error:
            settlement_failure = replace(
                failure, code="PROVIDER_SETTLEMENT_FAILED", stage="reconciliation_write",
                public_message="The reconciliation write did not complete.",
            )
            report_failure(logger, "extraction.reconciliation_write_failed", settlement_failure,
                           settlement_error, project_id=project_id)
            if not isinstance(settlement_error, Exception):
                raise
            if not isinstance(exc, Exception):
                raise exc from None
            raise ProviderReconciliationWriteFailed(failure, settlement_failure, settlement_error) from exc
        if not isinstance(exc, Exception):
            raise
        error = ExtractionSafetyError(failure.public_message)
        error.failure = failure
        raise error from exc


def extract(project_id, slot, platform, url, *, cached_metadata=None, cached_transcript=None):
    if platform not in SUPPORTED_PLATFORMS:
        raise ExtractionSafetyError("Unsupported extraction platform.")
    settings = get_settings()
    configuration(settings)
    canonical = input_url(url, platform, settings)
    def safe_request(operation, maximum):
        for attempt in range(maximum):
            try:
                return request(project_id, slot, canonical, platform, operation)
            except SafePreSendFailure:
                if attempt + 1 >= maximum:
                    raise
    metadata = cached_metadata
    if metadata is None:
        if platform == "youtube":
            from app.extraction.youtube_enrichment import verified_metadata
            metadata = verified_metadata(project_id, canonical, settings)
        if metadata is None:
            payload = safe_request("metadata", setting_value(settings, "extraction_metadata_attempts_per_slot"))
            metadata = _normalized_metadata(project_id, slot, platform, url, canonical, payload, settings,
                                            enrich_missing=False)
    metadata.slot, metadata.url = slot, url
    from app.services.execution_authority import current_execution
    if current_execution.get() is not None:
        from app.db.repositories.storage_repository import persist_metadata_checkpoint
        persist_metadata_checkpoint(project_id, slot, metadata, canonical, settings)

    combined = combine(metadata, cached_transcript)
    if combined is not None:
        combined.metadata.transcript_evidence["raw_cache_reused"] = True
        return combined
    transcript_failure = {}
    try:
        transcript = safe_request("native_transcript", setting_value(settings, "extraction_transcript_attempts_per_slot")) or {}
    except ConfirmedProviderRejection as exc:
        # A durably rejected caption request has ended. Keep the verified metadata
        # and let the existing evidence/receipt checks determine partial eligibility.
        metadata.error_message = exc.failure.public_message
        transcript_failure = {"acquisition_status": "provider_rejected", "provider_error_code": exc.failure.code,
                              "provider_status": exc.failure.provider_status}
        transcript = {}
        report_failure(logger, "extraction.transcript_unavailable", exc.failure, level=logging.WARNING,
                       project_id=project_id, slot=slot, platform=platform)
    except Exception as exc:
        if current_execution.get() is not None:
            report_failure(logger, "extraction.metadata_retained", classify_failure(exc, Failure(
                "TRANSCRIPT_EXTRACTION_FAILED", "extraction", "transcript_extraction", "Validated metadata was retained.",
            )), level=logging.INFO, project_id=project_id, slot=slot, platform=platform)
        raise
    segments = _segments_from_payload(transcript)
    metadata.transcript_language = transcript.get("lang")
    metadata.transcript_source = "supadata_platform_captions" if segments else "unavailable"
    metadata.transcript_source_note = "Native platform captions only; original audio language has not been verified."
    metadata.extraction_status = "ready" if segments else "partial"
    if segments:
        metadata.missing_fields = [field for field in metadata.missing_fields if field != "transcript"]
    metadata.transcript_evidence = {"provenance": {
        **metadata._capture["provenance"], "provider": "supadata", "caption_track_language": transcript.get("lang"),
        "requested_languages": [settings.transcript_language] if settings.transcript_language != "multi" else settings.transcript_fallback_language_list[:1],
        "caption_kind": "translated" if transcript.get("isTranslated") is True else "unknown",
        "audio_language_verified": False, "selection_reason": "bounded_native_preferred_language_with_provider_fallback",
        **transcript_failure,
    }}
    return validate_extraction(VideoExtractionResult(metadata=metadata, transcript_segments=segments))


def _normalized_metadata(project_id, slot, platform, url, canonical, payload, settings, *, enrich_missing=True):
    if payload is None:
        raise ExtractionSafetyError("Provider metadata is unavailable; no transcript request was made.")
    if payload.get("platform") != platform or payload.get("type") != "video" or input_url(payload.get("url"), platform, settings) != canonical:
        raise ExtractionSafetyError("Provider metadata identity does not match the requested video.")
    duration = checked_duration((payload.get("media") or {}).get("duration"), settings)
    captured_at = datetime.now(UTC).isoformat()
    stats = payload.get("stats") if isinstance(payload.get("stats"),dict) else {}
    def count(name):return public_count(stats.get(name))
    author = payload.get("author") if isinstance(payload.get("author"),dict) else {}
    extra = payload.get("additionalData") if isinstance(payload.get("additionalData"),dict) else {}
    info = {"title": payload.get("title"), "description": payload.get("description"),
            "uploader": author.get("displayName"), "uploader_id": author.get("username"),
            "view_count": count("views"), "like_count": count("likes"),
            "comment_count": count("comments"), "reaction_count": count("reactions"),
            "share_count": count("shares"), "duration": math.ceil(duration),
            "thumbnail": (payload.get("media") or {}).get("thumbnailUrl"), "tags": payload.get("tags"),
            "upload_date": payload.get("createdAt"),
            "subscriber_count": public_count(extra.get("subscriberCount",author.get("subscriberCount"))) if platform == "youtube" else None,
            "follower_count": public_count(extra.get("followerCount",author.get("followerCount"))) if platform != "youtube" else None}

    field_provenance = {}
    if enrich_missing and platform == "youtube" and any(info.get(k) is None for k in ("view_count","like_count","comment_count","subscriber_count","upload_date")):
        from app.extraction.youtube_enrichment import enrich
        info, field_provenance = enrich(project_id, canonical, info, settings)

    metadata = normalize_metadata(platform=platform, url=url, slot=slot, info=info,
                                  extraction_status="partial",
                                  metric_source_note="Confirmed Supadata public metadata; missing counts are unavailable.")
    provenance = {"provider": "supadata",
        "extraction_policy": POLICY_VERSION, "metadata_mapping_version": METADATA_MAPPING_VERSION, "field_provenance": field_provenance,
        "metric_availability": {name: "available" if info.get({"views":"view_count","likes":"like_count","comments":"comment_count","shares":"share_count"}[name]) is not None else "unavailable" if stats.get(name) is None else "invalid" for name in ("views", "likes", "comments", "shares")},
        "primary_metric_availability": {name: "available" if count(name) is not None else "unavailable" if stats.get(name) is None else "invalid" for name in ("views", "likes", "comments", "shares")}, "source_url_fingerprint": accounting.source_key("source", canonical)}
    capture_metadata(metadata, canonical, duration, provenance, captured_at=captured_at)
    return metadata


def compatible_cache(result, settings):
    checked_duration(result.metadata.duration_seconds, settings)
    policy=(result.metadata.transcript_evidence.get("provenance") or {}).get("extraction_policy")
    # Existing bounded YouTube snapshots retain the same native-caption safeguards.
    return policy == POLICY_VERSION or result.metadata.platform == "youtube" and policy == "bounded-native-1.0.0"

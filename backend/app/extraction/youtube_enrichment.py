"""Optional quota-bounded official metadata enrichment. No scraping, media or AI calls."""
import json
import math
import re
from time import monotonic
from datetime import datetime, UTC
from urllib.parse import urlsplit, parse_qs
import httpx
from app.core.access import require_principal
from app.core.config import setting_value
from app.core.request_limits import client, enforce_rate
from app.db.session import database_session
from app.services.execution_authority import ExecutionRejected, fence_write, reject, require_execution

QUOTA_SCRIPT="local n=redis.call('INCR',KEYS[1]); if n==1 then redis.call('EXPIRE',KEYS[1],172800) end; return n"


def _request(project_id, endpoint, params, settings, principal):
    enforce_rate(settings, principal.user_id, "paid")
    count = client(settings.redis_url).eval(
        QUOTA_SCRIPT, 1, "youtube-enrichment:" + datetime.now(UTC).strftime("%Y-%m-%d"),
    )
    if count > settings.youtube_enrichment_daily_units:
        raise ValueError("Official metadata daily quota reached.")
    with database_session() as session:
        fence_write(session, project_id, "provider_enrichment", "extraction")
    seconds = setting_value(settings, "youtube_channel_timeout_seconds" if endpoint == "channels"
                            else "youtube_metadata_timeout_seconds")
    started = monotonic()
    timeout = httpx.Timeout(seconds, connect=min(setting_value(settings, "http_connect_timeout_seconds"), seconds))
    with httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False,
                      transport=httpx.HTTPTransport(retries=0)) as http:
        with http.stream("GET", "https://www.googleapis.com/youtube/v3/" + endpoint,
                         params={**params, "key": settings.youtube_api_key}) as response:
            if response.status_code != 200:
                raise ValueError("Official metadata unavailable.")
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > settings.extraction_max_response_bytes or monotonic() - started > seconds:
                    raise ValueError("Official metadata response exceeded bounds.")
            result = json.loads(body)
            return result.get("items", []) if isinstance(result, dict) else []


def verified_metadata(project_id, canonical_url, settings):
    """Use the existing quota-fenced official API before paid metadata extraction."""
    if (not getattr(settings, "youtube_metadata_enrichment_enabled", False)
            or settings.provider_emergency_stop or not settings.youtube_api_key or not settings.redis_url):
        return None
    principal = require_principal()
    execution = require_execution("provider_enrichment", "extraction")
    if (execution.project_id, execution.user_id) != (project_id, principal.user_id):
        reject("EXECUTION_OWNERSHIP_MISMATCH", "provider_enrichment", execution)
    from app.extraction.accounting import historical_source_blocked
    from app.extraction.policy import checked_duration, source_key, ExtractionSafetyError
    from app.extraction.cache import capture_metadata, METADATA_MAPPING_VERSION
    from app.extraction.bounded_provider import public_count
    from app.extraction.policy import POLICY_VERSION
    from app.extractors.metadata_normalizer import normalize_metadata
    from app.services.source_recovery import uses_recovery

    key = source_key(principal.user_id, canonical_url)
    with database_session() as session:
        if (historical_source_blocked(session, principal.user_id, key, reservation_id=execution.reservation_id)
                or uses_recovery(session, principal.user_id, execution.reservation_id, key)):
            return None
    video_id = parse_qs(urlsplit(canonical_url).query).get("v", [None])[0]
    if video_id is None:
        return None
    try:
        rows = _request(project_id, "videos", {
            "part": "snippet,statistics,contentDetails,status", "id": video_id,
        }, settings, principal)
        row = next((row for row in rows if row.get("id") == video_id), None)
        if row is None or (row.get("status") or {}).get("privacyStatus") != "public":
            return None
        snippet = row.get("snippet") or {}
        if snippet.get("liveBroadcastContent", "none") != "none":
            return None
        duration_text = (row.get("contentDetails") or {}).get("duration")
        match = re.fullmatch(r"P(?:(\d+)D)?T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", duration_text or "")
        if match is None:
            return None
        duration = checked_duration(sum(float(value or 0) * factor for value, factor in
                                       zip(match.groups(), (86400, 3600, 60, 1))), settings)
        stats = row.get("statistics") or {}
        info = {
            "title": snippet.get("title"), "description": snippet.get("description"),
            "uploader": snippet.get("channelTitle"), "uploader_id": snippet.get("channelId"),
            "duration": math.ceil(duration), "upload_date": snippet.get("publishedAt"),
            "tags": snippet.get("tags"), "view_count": public_count(stats.get("viewCount")),
            "like_count": public_count(stats.get("likeCount")), "comment_count": public_count(stats.get("commentCount")),
        }
        observed = datetime.now(UTC).isoformat()
        field_provenance = {name: {"provider": "youtube_data_api", "source_id": video_id, "observed_at": observed}
                            for name, value in info.items() if value is not None}
        channel_id = snippet.get("channelId")
        if isinstance(channel_id, str) and channel_id:
            try:
                channels = _request(project_id, "channels", {"part": "statistics", "id": channel_id}, settings, principal)
                channel = next((item for item in channels if item.get("id") == channel_id), None)
                counts = (channel or {}).get("statistics") or {}
                subscribers = public_count(counts.get("subscriberCount")) if not counts.get("hiddenSubscriberCount") else None
                if subscribers is not None:
                    info["subscriber_count"] = subscribers
                    field_provenance["subscriber_count"] = {
                        "provider": "youtube_data_api", "source_id": channel_id,
                        "observed_at": datetime.now(UTC).isoformat(),
                        "limitation": "Current publicly reported subscriber count may be rounded; not historical creator size.",
                    }
            except ExecutionRejected:
                raise
            except Exception:
                pass  # Optional channel enrichment cannot discard verified video metadata.
        metadata = normalize_metadata(platform="youtube", url=canonical_url, info=info,
                                      extraction_status="partial", metric_source_note="Verified YouTube Data API metadata; missing counts are unavailable.")
        capture_metadata(metadata, canonical_url, duration, {
            "provider": "youtube_data_api", "metadata_mapping_version": METADATA_MAPPING_VERSION,
            "extraction_policy": POLICY_VERSION, "source_url_fingerprint": source_key("source", canonical_url),
            "field_provenance": field_provenance,
        }, captured_at=observed)
        return metadata
    except (ExecutionRejected, ExtractionSafetyError):
        raise
    except Exception:
        # A failed optional official request never authorizes transcription.
        return None


def enrich(project_id, canonical_url, info, settings):
    if not getattr(settings,'youtube_metadata_enrichment_enabled',False):return info,{}
    if settings.provider_emergency_stop or not settings.youtube_api_key or not settings.redis_url:return info,{}
    principal=require_principal()
    execution = require_execution("provider_enrichment", "extraction")
    if execution.project_id != project_id:
        reject("EXECUTION_OWNERSHIP_MISMATCH", "provider_enrichment", execution)
    from app.extraction.policy import source_key
    from app.services.source_recovery import uses_recovery

    from app.extraction.bounded_provider import public_count
    video_id=parse_qs(urlsplit(canonical_url).query).get('v',[None])[0]
    if not video_id:return info,{}
    original=dict(info); provenance={}
    def call(endpoint, params):
        return _request(project_id, endpoint, params, settings, principal)
    try:
        with database_session() as session:
            if uses_recovery(session, principal.user_id, execution.reservation_id, source_key(principal.user_id, canonical_url)):
                return info, {}
        records=call('videos',dict(part='snippet,statistics',id=video_id))
        row=next((r for r in records if r.get('id')==video_id),None)
        if not row:return info,{}
        observed=datetime.now(UTC).isoformat();stats=row.get('statistics') or {};snippet=row.get('snippet') or {}
        candidate={key:public_count(stats.get(field)) for key,field in [('view_count','viewCount'),('like_count','likeCount'),('comment_count','commentCount')]}
        known={k for k,v in candidate.items() if v is not None}; existing={k for k in candidate if info.get(k) is not None}
        # Replace the count group only when the official snapshot preserves all known fields and fills a gap.
        if existing<known:
            info={**info,**candidate}
            for key,value in candidate.items():
                if value is not None:provenance[key]=dict(provider='youtube_data_api',observed_at=observed,source_id=video_id)
            provenance['previous_count_snapshot']={k:original.get(k) for k in candidate}
        if not info.get('upload_date') and snippet.get('publishedAt'):
            info={**info,'upload_date':snippet['publishedAt']}
            provenance['upload_date']=dict(provider='youtube_data_api',observed_at=observed,source_id=video_id)
        if info.get('subscriber_count') is None and snippet.get('channelId'):
            channels=call('channels',dict(part='statistics',id=snippet['channelId']))
            channel=next((c for c in channels if c.get('id')==snippet['channelId']),None)
            counts=(channel or {}).get('statistics') or {}
            count=public_count(counts.get('subscriberCount')) if not counts.get('hiddenSubscriberCount') else None
            if count is not None:
                info={**info,'subscriber_count':count}
                provenance['subscriber_count']=dict(provider='youtube_data_api',observed_at=datetime.now(UTC).isoformat(),source_id=snippet['channelId'],
                    limitation='Current publicly reported subscriber count may be rounded; not historical creator size.')
    except ExecutionRejected:
        raise
    except Exception:
        # Optional enrichment cannot discard a successful primary snapshot; never log credentials/URL query.
        provenance['enrichment_status']='partial_or_unavailable'
    return info,provenance

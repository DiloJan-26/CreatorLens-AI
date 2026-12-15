"""Shared provider request pacing; Redis failure cannot enable extraction."""
from app.core.config import setting_value
from app.core.failures import Failure
import time
from app.core.request_limits import client
from app.extraction.policy import ExtractionSafetyError


def enforce_provider_rate(settings, *, connection=None):
    # Shared conservative pacing without operator-entered provider plan claims.
    interval = setting_value(settings,'supadata_request_interval_ms')
    if interval < 1000:
        raise ExtractionSafetyError("Supadata requests must be paced at no more than one per second.")
    deadline = time.monotonic() + settings.extraction_timeout_seconds
    key = "creatorlens:provider-pace:supadata"
    try:
        redis = connection or client(settings.redis_url)
        while time.monotonic() < deadline:
            if redis.set(key, "busy", nx=True, px=interval):
                return
            time.sleep(min(.1, max(0, deadline-time.monotonic())))
    except Exception as exc:
        error = ExtractionSafetyError("Provider pacing admission is unavailable; no external request sent.")
        error.failure = Failure("ADMISSION_UNAVAILABLE", "redis", "provider_pacing", str(error))
        raise error from exc
    error = ExtractionSafetyError("Provider pacing deadline reached; no external request sent.")
    error.failure = Failure("PROVIDER_PACING_LIMIT", "redis", "provider_pacing", str(error))
    raise error

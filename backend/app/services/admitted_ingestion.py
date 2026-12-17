"""Reserve credit, job and outbox atomically before any broker publication."""
from fastapi import HTTPException

from app.core.access import owned_project, require_principal
from app.core.config import get_settings
from app.core.logging import bind_diagnostics
from app.extraction.accounting import historical_source_blocked, historical_source_denial
from app.extraction.policy import input_url, source_key, SUPPORTED_PLATFORMS, ExtractionSafetyError
from app.core.request_limits import enforce_rate
from app.db.session import database_session
from app.db.models.account import DispatchOutbox
from app.db.repositories.job_repository import JobRepository
from app.services.account_usage import existing_reservation, lock_entitlement, reserve, validate_idempotency_key
from app.services.execution_authority import initialize_deadlines
from app.services.maintenance import maintain_owner
from app.services.project_service import has_reusable_extraction
from app.services.provider_admission import paid_configuration
from app.services.source_recovery import available_grant, bind_grant
from app.schemas.ingestion import IngestionStartResponse, IngestionJobStatus


def _validate_sources(session, project, user_id, settings):
    sources = []
    for slot in ("content_1", "content_2"):
        platform = getattr(project, slot + "_platform")
        if platform not in SUPPORTED_PLATFORMS:
            raise HTTPException(422, "Use YouTube, Instagram or Facebook video URLs.")
        try:
            canonical = input_url(getattr(project, slot + "_url"), platform, settings)
        except (ExtractionSafetyError, ValueError):
            raise HTTPException(422, "Use a canonical public video URL. For Facebook, copy the Reel, watch or page video URL instead of a shortened share link.") from None
        sources.append((slot, platform, canonical))
    grants = {}
    for slot, platform, canonical in sources:
        key = source_key(user_id, canonical)
        if (not historical_source_blocked(session, user_id, key)
                or has_reusable_extraction(session, canonical, platform, settings)):
            continue
        # A paid recovery covers one slot only. Duplicate aliases can still use the cache.
        if sources[0][2] == sources[1][2]:
            raise historical_source_denial()
        grant = available_grant(session, user_id, key, settings)
        if grant is None:
            raise historical_source_denial()
        grants[slot] = grant
    return grants


def _admission_response(session, project_id, reservation):
    job_id = reservation.job_id
    if not job_id:
        raise RuntimeError("Accepted analysis has no durable job identity.")
    bind_diagnostics(project_id=project_id, job_id=job_id, reservation_id=reservation.id)
    job = JobRepository(session).get(job_id)
    return IngestionStartResponse(
        project_id=project_id, job_id=job_id, status=IngestionJobStatus(job.status) if job else IngestionJobStatus.PENDING,
        status_url=f"/api/projects/{project_id}/status?job_id={job_id}",
        message="Analysis admitted. Dispatch is durable; retry the same Idempotency-Key if the broker is unavailable.",
    )


def start(project_id, key):
    settings = get_settings()
    principal = require_principal()
    enforce_rate(settings, principal.user_id, "analysis")
    validate_idempotency_key(key)
    with database_session() as session:
        project = owned_project(session, project_id, principal)
        if lock_entitlement(session, principal.user_id) is None:
            raise HTTPException(403, "No entitlement.")
        existing = existing_reservation(session, principal.user_id, project, key)
        response = _admission_response(session, project_id, existing) if existing is not None else None
        if response is None:
            paid_configuration(settings, "extraction")
            _validate_sources(session, project, principal.user_id, settings)

    if response is None:
        # Maintenance can touch the broker. Release preflight locks before running it.
        maintain_owner(admission=True)
        with database_session() as session:
            grants = {}

            def validate_new(project):
                grants.update(_validate_sources(session, project, principal.user_id, settings))

            # Recheck both the key and source eligibility under the entitlement lock.
            reservation, created = reserve(
                session, principal, project_id, key, validate_new=validate_new,
            )
            if created:
                jobs = JobRepository(session)
                job = jobs.create(project_id)
                initialize_deadlines(session, job, settings)
                reservation.job_id = job.id
                jobs.set_task_id(job.id, job.id)
                for slot, grant in grants.items():
                    bind_grant(session, reservation, slot, grant)
                session.add(DispatchOutbox(id=job.id, reservation_id=reservation.id,
                                           task_name="creatorlens.ingest_project", argument=job.id, state="pending"))
            response = _admission_response(session, project_id, reservation)
    else:
        try:
            paid_configuration(settings, "extraction")
        except HTTPException:
            return response

    from app.workers.dispatch_outbox import dispatch
    dispatch(only_id=response.job_id)
    return response

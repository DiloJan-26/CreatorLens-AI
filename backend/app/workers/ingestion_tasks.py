from app.workers.owned_execution import owned_task
import logging

from app.core.logging import diagnostic_scope

from app.schemas.ingestion import IngestionJobStatus
from app.services.project_service import extract_project_videos
from app.workers.celery_app import celery_app
from app.workers.job_runtime import (
    job_context,
    retry_or_fail_job,
    start_or_restart_job,
    transition_job,
)


logger = logging.getLogger(__name__)


@celery_app.task(
    bind=True,
    name="creatorlens.ingest_project",
)
@owned_task("extraction")
def ingest_project_task(self, job_id: str) -> dict[str, str]:
    from app.core.access import require_principal
    require_principal()
    project_id, current = job_context(job_id)
    if current in {
        IngestionJobStatus.EMBEDDING,
        IngestionJobStatus.INDEXING,
        IngestionJobStatus.READY,
        IngestionJobStatus.PARTIAL_READY,
        IngestionJobStatus.FAILED,
    }:
        logger.info(
            "Ignoring duplicate or superseded ingestion delivery job_id=%s "
            "project_id=%s status=%s",
            job_id,
            project_id,
            current.value,
        )
        return {"job_id": job_id, "status": current.value}

    try:
        if not start_or_restart_job(
            job_id,
            IngestionJobStatus.EXTRACTING_METADATA,
        ):
            return {"job_id": job_id, "status": job_context(job_id)[1].value}

        logger.info(
            "Worker extraction started job_id=%s project_id=%s",
            job_id,
            project_id,
        )
        with diagnostic_scope(job_id=job_id, project_id=project_id,
                              task_id=getattr(self.request, "id", None)):
            extract_project_videos(project_id)
        transition_job(job_id, IngestionJobStatus.EXTRACTING_TRANSCRIPT)
        transition_job(job_id, IngestionJobStatus.CHUNKING)

        # The index worker builds from persisted sources and publishes only after verification.
        from app.db.session import database_session
        from app.services.account_usage import latest_reservation
        from app.workers.owned_execution import queue_index
        with database_session() as session:
            reservation_id=latest_reservation(session,project_id).id
        queue_index(reservation_id,job_id)
        logger.info(
            "Worker extraction completed and indexing queued job_id=%s "
            "project_id=%s",
            job_id,
            project_id,
        )
        return {"job_id": job_id, "status": IngestionJobStatus.CHUNKING.value}
    except Exception as exc:
        terminal_status = retry_or_fail_job(
            self,
            job_id=job_id,
            project_id=project_id,
            exc=exc,
            error_code="INGESTION_FAILED",
            fallback_message="Background ingestion failed.",
        )
        return {"job_id": job_id, "status": terminal_status.value}


from app.workers.owned_execution import owned_task
import logging

from app.core.logging import diagnostic_scope
from app.core.failures import Failure, OperationFailure

from app.rag.indexing_service import index_project
from app.services.execution_authority import require_execution, reject
from app.schemas.ingestion import IngestionJobStatus
from app.services.storage_compat_service import (
    list_video_records,
)
from app.workers.celery_app import celery_app
from app.workers.job_runtime import (
    complete_indexed_job,
    retry_or_fail_job,
    transition_job,
)


logger = logging.getLogger(__name__)


class EvidenceIndexingError(OperationFailure):
    """Raised when the existing indexing service reports a failed result."""

    def __init__(self, message):
        super().__init__(Failure("INDEXING_FAILED", "indexing", "index_result", message, retryable=False))


def completion_status_for_content(
    content_items: list[dict],
) -> IngestionJobStatus:
    usable_items = [
        item
        for item in content_items
        if str(item.get("extraction_status")) in {"ready", "partial"}
    ]
    if not usable_items:
        return IngestionJobStatus.FAILED

    has_two_complete_items = len(usable_items) >= 2 and all(
        str(item.get("extraction_status")) == "ready"
        and bool(item.get("transcript_available"))
        for item in usable_items
    )
    return (
        IngestionJobStatus.READY
        if has_two_complete_items
        else IngestionJobStatus.PARTIAL_READY
    )


@celery_app.task(
    bind=True,
    name="creatorlens.index_project",
)
@owned_task("index")
def index_project_task(self, job_id: str) -> dict[str, str]:
    execution = require_execution("index_worker", "index")
    if execution.job_id != job_id:
        reject("EXECUTION_OWNERSHIP_MISMATCH", "index_worker", execution)
    project_id = execution.project_id
    try:
        logger.info(
            "Worker embedding/indexing started job_id=%s project_id=%s",
            job_id,
            project_id,
        )
        with diagnostic_scope(job_id=job_id, project_id=project_id,
                              task_id=getattr(self.request, "id", None)):
            index_result = index_project(project_id, raise_on_failure=True)
        if index_result.status != "indexed":
            raise EvidenceIndexingError(
                index_result.message or "Evidence indexing failed."
            )
        transition_job(job_id, IngestionJobStatus.INDEXING)

        final_status = completion_status_for_content(
            list_video_records(project_id)
        )
        if final_status == IngestionJobStatus.FAILED:
            raise OperationFailure(Failure(
                "INDEX_EVIDENCE_MISSING", "indexing", "completion",
                "No usable extracted content remained after indexing.", retryable=False,
            ))

        complete_indexed_job(job_id, project_id, final_status)
        logger.info(
            "Worker indexing completed job_id=%s project_id=%s status=%s "
            "total_chunks=%s",
            job_id,
            project_id,
            final_status.value,
            index_result.total_chunks,
        )
        return {"job_id": job_id, "status": final_status.value}
    except Exception as exc:
        terminal_status = retry_or_fail_job(
            self,
            job_id=job_id,
            project_id=project_id,
            exc=exc,
            error_code="INDEXING_FAILED",
            fallback_message="Background evidence indexing failed.",
        )
        return {"job_id": job_id, "status": terminal_status.value}


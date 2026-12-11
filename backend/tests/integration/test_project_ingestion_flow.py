"""Pipeline-stage tests; signed route-to-owned-worker acceptance is tested separately."""
import pytest
from types import SimpleNamespace

from app.schemas.ingestion import IngestionJobStatus
from app.services.execution_authority import ExecutionClaim, ExecutionRejected, execution_scope
from app.workers import indexing_tasks, ingestion_tasks


def test_worker_pipeline_reaches_ready_without_runtime_services(monkeypatch) -> None:
    transitions: list[IngestionJobStatus] = []
    project_statuses: list[str] = []

    monkeypatch.setattr(ingestion_tasks, "extract_project_videos", lambda *_: None)
    monkeypatch.setattr(
        ingestion_tasks,
        "transition_job",
        lambda _job_id, state: transitions.append(state),
    )
    queued: list[tuple[str, str]] = []
    monkeypatch.setattr("app.workers.owned_execution.queue_index", lambda *args: queued.append(args))

    with execution_scope(ExecutionClaim("job-1", "project-1", "offline-reservation", "offline-pipeline-user", "extraction", 1)):
        extraction_result = ingestion_tasks.ingest_project_task.run.__wrapped__(ingestion_tasks.ingest_project_task,"job-1")

    assert extraction_result["status"] == IngestionJobStatus.CHUNKING.value
    assert queued == [("offline-reservation", "job-1")]
    assert transitions == [
        IngestionJobStatus.EXTRACTING_TRANSCRIPT,
        IngestionJobStatus.CHUNKING,
    ]

    transitions.clear()
    monkeypatch.setattr(
        indexing_tasks,
        "index_project",
        lambda *_args, **_kwargs: SimpleNamespace(
            status="indexed",
            message=None,
            total_chunks=4,
        ),
    )
    monkeypatch.setattr(
        indexing_tasks,
        "list_video_records",
        lambda *_: [
            {"extraction_status": "ready", "transcript_available": True},
            {"extraction_status": "ready", "transcript_available": True},
        ],
    )
    def complete_indexed(job_id, project_id, target):
        assert job_id == "job-1" and project_id == "project-1"
        project_statuses.append(target.value.lower())
        transitions.append(target)
    monkeypatch.setattr(indexing_tasks, "complete_indexed_job", complete_indexed)
    monkeypatch.setattr(
        indexing_tasks,
        "transition_job",
        lambda _job_id, state: transitions.append(state),
    )

    with execution_scope(ExecutionClaim("job-1", "project-1", "offline-reservation", "offline-pipeline-user", "index", 2)):
        indexing_result = indexing_tasks.index_project_task.run.__wrapped__(indexing_tasks.index_project_task,"job-1")

    assert indexing_result["status"] == IngestionJobStatus.READY.value
    assert transitions == [
        IngestionJobStatus.INDEXING,
        IngestionJobStatus.READY,
    ]
    assert project_statuses == ["ready"]


def test_ingestion_body_without_claim_cannot_start(monkeypatch) -> None:
    monkeypatch.setattr(ingestion_tasks, "extract_project_videos", lambda *_: pytest.fail("No execution claim"))
    with pytest.raises(ExecutionRejected):
        ingestion_tasks.ingest_project_task.run.__wrapped__(ingestion_tasks.ingest_project_task,"job-1")


@pytest.fixture(autouse=True)
def authorized_pipeline_stage_fixture():
    from app.core.access import current_principal
    from app.core.identity import Principal
    principal=current_principal.set(Principal("offline-pipeline-user","offline-session",1))
    try:yield
    finally:current_principal.reset(principal)

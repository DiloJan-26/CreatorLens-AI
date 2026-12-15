"""Reload authoritative ownership before work; no JWT/user ID in task payloads."""
from functools import wraps
from dataclasses import replace
import logging

from app.core.failures import Failure, OperationFailure, classify_failure
from app.core.logging import diagnostic_scope, report_failure
from uuid import uuid4
from celery.exceptions import Reject
from app.core.config import get_settings
from app.core.identity import Principal
from app.core.access import current_principal,owned_project
from app.db.session import database_session
from app.db.models.account import AppUser,DispatchOutbox
from app.db.models.ingestion_job import IngestionJob
from app.db.models.project import Project
from app.db.models.semantic_snapshot import SemanticSnapshot
from app.db.repositories.extraction_receipt_repository import verify_receipts
from app.db.repositories.job_repository import JobRepository, report_terminal_job
from app.schemas.ingestion import IngestionJobStatus, TERMINAL_JOB_STATUSES
from app.services.account_usage import lock_entitlement, lock_job_reservation
from app.services.provider_admission import admit,finish,operation_scope
from app.services.execution_authority import (
    ExecutionRejected, check_live_deadline, claim_phase, execution_scope, fence,
    lock_execution_project, require_execution, reject,
)


logger = logging.getLogger(__name__)


def owned_task(kind):
    def decorate(function):
        @wraps(function)
        def execute(*args,**kwargs):
            if kind == "semantic":
                raise Reject("Semantic generation is retired; preserve historical snapshots and reconcile pending reservations.", requeue=False)
            identifier=kwargs.get("snapshot_id" if kind=="semantic" else "job_id") or args[-1]
            operation=None
            execution = None
            with database_session() as session:
                resource=session.get(SemanticSnapshot if kind=="semantic" else IngestionJob,identifier)
                if resource is None:raise Reject("Unknown persisted work.",requeue=False)
                project = session.get(Project, resource.project_id)
                user_id = project.owner_user_id if project else None
                if not user_id or lock_entitlement(session, user_id) is None:
                    raise Reject("Work is no longer authorized; reconcile its reservation.", requeue=False)
                resource = JobRepository(session).get_for_update(identifier)
                if resource is None or resource.project_id != project.id:
                    raise Reject("Stale job identity.", requeue=False)
                reservation = lock_job_reservation(session, resource, user_id)
                user = session.get(AppUser, user_id, populate_existing=True)
                if not user or user.status != "active" or reservation is None:
                    raise Reject("Work is no longer authorized; reconcile its reservation.",requeue=False)
                principal=Principal(user.id,str(uuid4()),0)
                owned_project(session,resource.project_id,principal)
                if kind=="semantic":
                    from app.db.models.content_item import ContentItem
                    item=session.get(ContentItem,resource.content_id)
                    if not item or item.project_id!=resource.project_id or item.slot!=resource.slot:
                        raise Reject("Semantic content membership mismatch.",requeue=False)
                    if resource.status in {"ready","unavailable"}:return {"status":resource.status}
                    if resource.status!="pending":return {"status":"deduplicated"}
                    operation=admit(session,principal,resource.project_id,"semantic",slot=resource.slot,snapshot_id=identifier)
                else:
                    if resource.status in TERMINAL_JOB_STATUSES:
                        report_terminal_job(resource, duplicate=True)
                        return {"status":resource.status}
                    if reservation.state not in {"reserved", "processing"}:
                        raise Reject("Work is no longer authorized; reconcile its reservation.", requeue=False)
                    try:
                        delivery_id = getattr(getattr(args[0], "request", None), "id", None) if args else None
                        execution = claim_phase(session, resource, reservation, kind, get_settings(), delivery_id)
                    except ExecutionRejected as exc:
                        if exc.failure.code == "DUPLICATE_EXECUTION_CLAIM":
                            return {"status": "deduplicated"}
                        raise Reject(exc.failure.public_message, requeue=False) from None
                    except Exception as exc:
                        report_failure(logger, "worker.claim_policy_failed", classify_failure(exc, Failure(
                            "WORKER_PREFLIGHT_FAILED", "worker", "claim_policy",
                            "The worker could not verify execution availability.", dispatch="not_sent")),
                            exc, level=logging.WARNING, project_id=resource.project_id, job_id=identifier,
                            reservation_id=reservation.id)
                        raise
            handle=current_principal.set(principal)
            try:
                if execution is not None:
                    with execution_scope(execution), operation_scope(None), diagnostic_scope(
                        job_id=execution.job_id, project_id=execution.project_id, reservation_id=execution.reservation_id,
                        outbox_id=execution.outbox_id, execution_phase=execution.phase, execution_generation=execution.generation,
                    ):
                        report_failure(logger, "execution.claim_acquired", Failure(
                            "EXECUTION_CLAIM_ACQUIRED", "execution", "claim", "Worker execution authorized."),
                            level=logging.INFO)
                        return function(*args, **kwargs)
                with operation_scope(operation):
                    result=function(*args,**kwargs)
                known=not isinstance(result,dict) or result.get("error_code") not in {"SEMANTIC_TIMEOUT","SEMANTIC_EXTRACTION_FAILED","SEMANTIC_RATE_LIMIT"}
                finish(operation,known_response=known)
                return result
            except BaseException:
                finish(operation,known_response=False)
                raise
            finally:current_principal.reset(handle)
        return execute
    return decorate


def queue_index(reservation, job_id):
    boundary = "index_handoff"
    execution = require_execution(boundary, "extraction")
    if (job_id, reservation) != (execution.job_id, execution.reservation_id):
        reject("EXECUTION_OWNERSHIP_MISMATCH", boundary, execution)
    identifier = f"index:{job_id}"
    stage = "handoff_verification"
    try:
        with database_session() as session:
            job, _ = fence(session, execution, boundary)
            project = lock_execution_project(session, execution, boundary)
            verify_receipts(session, execution, project, boundary)
            if session.get(DispatchOutbox, identifier) is not None:
                reject("EXECUTION_OUTBOX_MISMATCH", boundary, execution)
            if job.status not in {IngestionJobStatus.EXTRACTING_METADATA, IngestionJobStatus.EXTRACTING_TRANSCRIPT}:
                reject("EXECUTION_PHASE_MISMATCH", boundary, execution)
            stage = "handoff_phase_transition"
            repository = JobRepository(session)
            if job.status == IngestionJobStatus.EXTRACTING_METADATA:
                repository.transition(job_id, IngestionJobStatus.EXTRACTING_TRANSCRIPT)
            repository.transition(job_id, IngestionJobStatus.CHUNKING)
            job.extraction_generation = execution.generation
            stage = "handoff_outbox_persistence"
            session.add(DispatchOutbox(id=identifier, reservation_id=reservation, task_name="creatorlens.index_project",
                                       argument=job_id, state="pending"))
            session.flush()
            stage = "handoff_lease_relinquishment"
            check_live_deadline(session, job, execution, boundary)
            job.lease_expires_at = None
            session.flush()
            stage = "handoff_commit"
    except ExecutionRejected as exc:
        if exc.failure.code.startswith("EXTRACTION_RECEIPT_"):
            raise OperationFailure(replace(
                exc.failure, public_message="The current analysis does not have verified evidence for both videos.",
            )) from exc
        raise
    except Exception as exc:
        failure = Failure("INDEX_HANDOFF_PERSISTENCE_FAILED", "execution", stage,
                          "Evidence indexing could not be queued.", retryable=False)
        report_failure(logger, "execution.index_handoff_transaction_failed", failure, exc,
                       job_id=job_id, project_id=execution.project_id, reservation_id=reservation,
                       outbox_id=identifier, execution_generation=execution.generation)
        raise OperationFailure(failure) from exc
    report_failure(logger, "execution.index_handoff_committed", Failure(
        "INDEX_HANDOFF_COMMITTED", "execution", boundary, "Index handoff committed."),
        level=logging.INFO, job_id=job_id, project_id=execution.project_id, reservation_id=reservation,
        outbox_id=identifier, execution_generation=execution.generation)
    from app.workers.dispatch_outbox import dispatch
    dispatch(only_id=identifier)

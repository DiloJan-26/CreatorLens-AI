"""Reload authoritative ownership before work; no JWT/user ID in task payloads."""
from functools import wraps
import logging

from app.core.failures import Failure, classify_failure
from app.core.logging import report_failure
from uuid import uuid4
from sqlalchemy import select
from celery.exceptions import Reject
from app.core.config import get_settings
from app.core.identity import Principal
from app.core.access import current_principal,owned_project
from app.db.session import database_session
from app.db.models.account import AppUser,AnalysisReservation,DispatchOutbox
from app.db.models.ingestion_job import IngestionJob
from app.db.models.project import Project
from app.db.models.semantic_snapshot import SemanticSnapshot
from app.db.repositories.job_repository import JobRepository, report_terminal_job
from app.schemas.ingestion import TERMINAL_JOB_STATUSES
from app.services.account_usage import lock_entitlement, lock_job_reservation
from app.services.provider_admission import admit,finish,operation_scope


logger = logging.getLogger(__name__)


def owned_task(kind):
    def decorate(function):
        @wraps(function)
        def execute(*args,**kwargs):
            if kind == "semantic":
                raise Reject("Semantic generation is retired; preserve historical snapshots and reconcile pending reservations.", requeue=False)
            identifier=kwargs.get("snapshot_id" if kind=="semantic" else "job_id") or args[-1]
            operation=None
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
                    if kind=="extraction":
                        outbox=session.scalar(select(DispatchOutbox).where(DispatchOutbox.id==identifier).with_for_update())
                        if not outbox or outbox.reservation_id!=reservation.id or outbox.task_name!="creatorlens.ingest_project" or outbox.argument!=identifier:
                            raise Reject("Missing authoritative ingestion outbox.",requeue=False)
                        if outbox.state=="claimed":return {"status":"deduplicated"}
                        if outbox.state not in {"pending","sent"}:return {"status":"deduplicated"}
                        from app.services.provider_admission import paid_configuration
                        try:
                            paid_configuration(get_settings(),"extraction")
                        except Exception as exc:
                            report_failure(logger, "worker.claim_policy_failed", classify_failure(exc, Failure(
                                "WORKER_PREFLIGHT_FAILED", "worker", "claim_policy",
                                "The worker could not verify extraction availability.", dispatch="not_sent")),
                                exc, level=logging.WARNING, project_id=resource.project_id, job_id=identifier,
                                reservation_id=reservation.id, outbox_id=outbox.id)
                            raise
                        outbox.state="claimed"
                        from app.services.account_usage import event
                        event(session,user.id,"ingestion_claimed",identifier)
                reservation.state="processing"
                outbox=session.get(DispatchOutbox,identifier)
                if outbox:outbox.state="claimed"
            handle=current_principal.set(principal)
            try:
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


def queue_index(reservation,job_id):
    identifier="index:"+job_id
    with database_session() as session:
        if session.get(DispatchOutbox,identifier) is None:
            session.add(DispatchOutbox(id=identifier,reservation_id=reservation,task_name="creatorlens.index_project",argument=job_id,state="pending"))
    from app.workers.dispatch_outbox import dispatch
    dispatch(only_id=identifier)

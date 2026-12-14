"""Run bounded, opportunistic recovery using the existing transactional boundaries."""

from dataclasses import asdict, dataclass
from functools import partial
import logging
import time

from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout

from app.core.access import current_principal, require_principal
from app.core.config import get_settings, setting_value
from app.core.failures import Failure
from app.core.logging import diagnostic_scope, report_failure
from app.db.session import DatabaseConfigurationError, database_session, maintenance_sql_limits
from app.services import execution_recovery as execution
from app.services import maintenance_coordination as coordination
from app.services import usage_reconciliation as financial
from app.workers import dispatch_outbox as relay


logger = logging.getLogger(__name__)
SHARED_JOBS = 5
PROVIDERS = 10
CREDITS = 5
OUTBOX = 2


@dataclass(slots=True)
class MaintenanceResult:
    trigger: str
    status: str = "completed"
    maintenance_id: str | None = None
    jobs_examined: int = 0
    jobs_closed: int = 0
    indexing_recovered: int = 0
    providers_reconciled: int = 0
    reservations_resolved: int = 0
    credits_released: int = 0
    outbox_attempts: int = 0
    outbox_acknowledged: int = 0
    deferred: int = 0
    failures: int = 0
    additional_work: str = "none_seen"
    elapsed_ms: int = 0


def _log(result, code, *, phase="coordination", row=None, exc=None, level=logging.INFO, **fields):
    if row is not None:
        fields["reservation_id"] = row.reservation_id
        fields[{"execution": "job_id", "provider": "provider_operation_id",
                "credit": "reservation_id", "outbox": "outbox_id"}[phase]] = row.id
    report_failure(
        logger, "maintenance." + code.lower(),
        Failure(code, "maintenance", phase, "Opportunistic maintenance evaluated."),
        exc, level=level, maintenance_id=result.maintenance_id, maintenance_trigger=result.trigger, **fields,
    )


def _dependency_failed(exc):
    if isinstance(exc, (DatabaseConfigurationError, PoolTimeout)):
        return True
    return isinstance(exc, OperationalError) and getattr(exc.orig, "sqlstate", None) not in {"55P03", "57014"}


class _Pass:
    def __init__(self, lease, result, owner, seconds):
        self.lease, self.result, self.owner = lease, result, owner
        self.deadline = time.monotonic() + seconds

    def stop(self, reason):
        if self.result.status == "completed":
            self.result.status = reason
            self.result.additional_work = "unknown"
            _log(self.result, reason.upper())

    def ready(self, *, check_lease=True):
        if self.result.status != "completed":
            return False
        if time.monotonic() >= self.deadline:
            self.stop("work_budget_exhausted")
            return False
        return not check_lease or self.authorized()

    def authorized(self):
        if not coordination.active(self.lease):
            self.stop("authority_lost")
            return False
        return True

    def fail(self, phase, exc, row=None, **fields):
        self.result.failures += 1
        if self.result.additional_work == "none_seen":
            self.result.additional_work = "unknown"
        unavailable = _dependency_failed(exc)
        _log(self.result, "DEPENDENCY_UNAVAILABLE" if unavailable else "ITEM_FAILED",
             phase=phase, row=row, exc=exc, level=logging.WARNING, **fields)
        if unavailable:
            self.stop("dependency_unavailable")

    def phase(self, name, select_candidates, process, limit, *, skip=(), cursor=True):
        examined = 0
        if not limit:
            return examined
        try:
            if not self.ready():
                return examined
            after = self.lease.cursors.get(name) if cursor else None
            capacity = limit + len(skip) + 1
            with database_session() as session:
                rows = list(select_candidates(session, owner_user_id=self.owner, after=after, limit=capacity))
                if after is not None and len(rows) < capacity and self.ready(check_lease=False):
                    wrapped = select_candidates(session, owner_user_id=self.owner, after=None,
                                                limit=capacity - len(rows))
                    rows.extend(row for row in wrapped if row.id <= after)
            if after is not None and not rows and self.ready(check_lease=False):
                if not coordination.checkpoint(self.lease, name, None):
                    self.stop("authority_lost")
            rows = [row for row in rows if row.id not in skip]
            if len(rows) > limit:
                self.result.additional_work = "observed"
            for row in rows[:limit]:
                if not self.ready(check_lease=not cursor):
                    break
                if cursor and not coordination.checkpoint(self.lease, name, row.id):
                    self.stop("authority_lost")
                    break
                if not self.ready(check_lease=False):
                    break
                examined += 1
                try:
                    process(row)
                except Exception as exc:
                    self.fail(name, exc, row)
        except Exception as exc:
            self.fail(name, exc)
        return examined


def _work(work, settings, *, admission):
    result = work.result
    recovered_outboxes = {}
    recovered_reservation = None

    def recover(row):
        nonlocal recovered_reservation
        result.jobs_examined += 1
        outcome = execution.recover_job(row.id, settings=settings, owner_user_id=row.user_id)
        if outcome.action == "closed":
            result.jobs_closed += 1
            recovered_reservation = outcome.reservation_id
            if outcome.reconciliation_required:
                _log(result, "FINANCIAL_REVIEW_PENDING", phase="execution", row=row)
        elif outcome.action == "index_requeued":
            result.indexing_recovered += 1
            recovered_outboxes[outcome.outbox_id] = row
        else:
            result.deferred += 1
        _log(result, "EXECUTION_RECOVERY_EVALUATED", phase="execution", row=row,
             maintenance_decision=outcome.action, maintenance_reason=outcome.reason)

    def provider(row):
        outcome = financial.reconcile_provider_operation(
            row.id, owner_user_id=row.user_id, review_seconds=settings.reconciliation_after_seconds,
        )
        result.providers_reconciled += int(outcome.changed and outcome.decision in {"verified_no_send", "uncertain"})
        if outcome.review_required or not outcome.changed:
            result.deferred += 1
        if outcome.review_required:
            _log(result, "PROVIDER_REVIEW_RETAINED", phase="provider", row=row,
                 maintenance_decision=outcome.decision)

    def credit(row):
        outcome = financial.reconcile_failed_reservation(row.id, owner_user_id=row.user_id)
        result.reservations_resolved += int(outcome.changed)
        result.credits_released += outcome.credits_released
        if outcome.review_required:
            result.deferred += 1
        _log(result, "CREDIT_RECONCILIATION_EVALUATED", phase="credit", row=row,
             maintenance_decision=outcome.reason, maintenance_credits_released=outcome.credits_released)

    def publish(identifier, owner):
        outcome = relay.publish_outbox_item(identifier, settings, owner_user_id=owner, before_send=work.authorized)
        result.outbox_attempts += outcome.attempts
        result.outbox_acknowledged += outcome.acknowledged
        result.failures += outcome.failures
        result.deferred += int(outcome.deferred)
        if outcome.failures:
            result.additional_work = "unknown"
        if outcome.broker_unavailable:
            work.stop("broker_unavailable")

    def providers():
        exact = recovered_reservation if admission else None
        if not admission or exact is not None:
            work.phase("provider", partial(financial.provider_candidates, reservation_id=exact,
                                          review_seconds=settings.reconciliation_after_seconds),
                       provider, min(PROVIDERS, settings.reconciliation_batch_size), cursor=not admission)

    def credits():
        exact = recovered_reservation if admission else None
        work.phase("credit", partial(financial.credit_candidates, reservation_id=exact), credit,
                   1 if admission else min(CREDITS, settings.reconciliation_batch_size), cursor=exact is None)

    def outboxes():
        limit = min(1 if admission else OUTBOX, setting_value(settings, "outbox_batch_size"))
        published = []
        for identifier, row in recovered_outboxes.items():
            if len(published) >= limit:
                result.additional_work = "observed"
                break
            if not work.ready():
                break
            published.append(identifier)
            try:
                publish(identifier, row.user_id)
            except Exception as exc:
                work.fail("outbox", exc, outbox_id=identifier, reservation_id=row.reservation_id)
        if not admission:
            work.phase("outbox", relay.outbox_candidates, lambda row: publish(row.id, row.user_id),
                       limit - len(published), skip=published)

    steps = {
        "execution": partial(work.phase, "execution", execution.execution_candidates, recover,
                             1 if work.owner else SHARED_JOBS),
        "provider": providers,
        "credit": credits,
        "outbox": outboxes,
    }
    order = list(steps)
    if not admission:
        resume = work.lease.cursors.pop("resume_phase", None)
        if resume in steps:
            start = order.index(resume)
            order = order[start:] + order[:start]
    for position, name in enumerate(order):
        if work.ready(check_lease=False):
            steps[name]()
            resume = order[(position + 1) % len(order)]
        else:
            resume = name
        if result.status != "completed":
            if not admission and result.status == "work_budget_exhausted":
                # Give later phases an opportunity even under sustained, slow execution work.
                work.lease.cursors["resume_phase"] = resume
            break


def _run(trigger, *, owner=None, admission=False):
    start = time.monotonic()
    result = MaintenanceResult(trigger)
    scope = f"owner:{owner}" if owner is not None else "shared"
    _log(result, "INVOKED", level=logging.DEBUG)
    with maintenance_sql_limits():
        try:
            lease, status = coordination.acquire(scope)
        except Exception as exc:
            result.status, result.failures, result.additional_work = "claim_failed", 1, "unknown"
            result.elapsed_ms = round((time.monotonic() - start) * 1000)
            _log(result, "CLAIM_FAILED", exc=exc, level=logging.WARNING)
            return result
        if lease is None:
            result.status = status
            result.additional_work = "unknown"
            result.elapsed_ms = round((time.monotonic() - start) * 1000)
            _log(result, status.upper(), level=logging.DEBUG)
            return result
        result.maintenance_id = lease.token
        _log(result, "CLAIM_ACQUIRED", abandoned_lease=lease.replaced_abandoned)
        seconds = 4 if admission else 8 if owner is not None else 5 if trigger == "worker_postrun" else 10
        work = _Pass(lease, result, owner, seconds)
        try:
            with diagnostic_scope(maintenance_id=lease.token, maintenance_trigger=trigger):
                _work(work, get_settings(), admission=admission)
        except Exception as exc:
            work.fail("coordination", exc)
            work.stop("pass_failed")
        finally:
            try:
                if not coordination.finish(lease, cooldown_seconds=(
                    coordination.OWNER_COOLDOWN_SECONDS if owner is not None else coordination.SHARED_COOLDOWN_SECONDS
                )):
                    result.status = "authority_lost"
                    result.additional_work = "unknown"
                    _log(result, "AUTHORITY_LOST")
            except Exception as exc:
                result.status = "completion_failed"
                result.failures += 1
                result.additional_work = "unknown"
                _log(result, "COMPLETION_FAILED", exc=exc, level=logging.WARNING)
    result.elapsed_ms = round((time.monotonic() - start) * 1000)
    _log(result, "PASS_FINISHED", maintenance_summary=asdict(result))
    return result


def maintain_owner(*, admission=False):
    principal = require_principal()
    return _run("pre_admission" if admission else "account_refresh", owner=principal.user_id, admission=admission)


def maintain_shared(*, trigger):
    """Internal worker entry point. Authenticated requests must use owner maintenance."""
    if current_principal.get() is not None:
        raise RuntimeError("Shared maintenance requires a service context.")
    return _run(trigger)

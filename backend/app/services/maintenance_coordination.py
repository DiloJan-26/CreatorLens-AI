"""Short, fenced transactions for a shared maintenance cursor and lease."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import func, select

from app.core.access import insert_once
from app.db.models.maintenance import MaintenanceClaim
from app.db.session import database_session
from app.services.execution_authority import _utc, database_now


LEASE_SECONDS = 30
SHARED_COOLDOWN_SECONDS = 60
OWNER_COOLDOWN_SECONDS = 5


@dataclass(frozen=True, slots=True)
class Lease:
    scope: str
    token: str
    cursors: dict[str, str]
    replaced_abandoned: bool


def acquire(scope):
    with database_session() as session:
        row = session.get(MaintenanceClaim, scope)
        now = database_now(session)
        if row is not None:
            if status := _unavailable(row, now):
                return None, status
        else:
            insert_once(session, MaintenanceClaim, {
                "scope": scope, "next_allowed_at": now, "cursors": {},
            }, "scope")
        row = session.get(MaintenanceClaim, scope, with_for_update=True, populate_existing=True)
        now = database_now(session)
        if status := _unavailable(row, now):
            return None, status
        abandoned = row.token is not None
        row.token = str(uuid4())
        row.lease_until = now + timedelta(seconds=LEASE_SECONDS)
        return Lease(scope, row.token, dict(row.cursors), abandoned), "acquired"


def _unavailable(row, now):
    if row.lease_until is not None and _utc(row.lease_until) > now:
        return "busy"
    if _utc(row.next_allowed_at) > now:
        return "cooldown"
    return None


def _owned(lease, now):
    return (MaintenanceClaim.scope == lease.scope, MaintenanceClaim.token == lease.token,
            MaintenanceClaim.lease_until > now)


def _lease_clock(session):
    return func.clock_timestamp() if session.get_bind().dialect.name == "postgresql" else database_now(session)


def active(lease):
    with database_session() as session:
        now = _lease_clock(session)
        return session.scalar(select(MaintenanceClaim.scope).where(*_owned(lease, now))) is not None


def _lock_owned(session, lease):
    row = session.get(MaintenanceClaim, lease.scope, with_for_update=True, populate_existing=True)
    now = database_now(session)
    if row is None or row.token != lease.token or _utc(row.lease_until) <= now:
        return None, now
    return row, now


def checkpoint(lease, phase, identifier):
    """Fence the next item and durably advance the cursor, even if that item fails."""
    cursors = dict(lease.cursors)
    if identifier is None:
        cursors.pop(phase, None)
    else:
        cursors[phase] = identifier
    with database_session() as session:
        row, _ = _lock_owned(session, lease)
        if row is None:
            return False
        row.cursors = cursors
    lease.cursors.clear()
    lease.cursors.update(cursors)
    return True


def finish(lease, *, cooldown_seconds):
    with database_session() as session:
        row, now = _lock_owned(session, lease)
        if row is None:
            return False
        row.token = None
        row.lease_until = None
        row.next_allowed_at = now + timedelta(seconds=cooldown_seconds)
        row.cursors = dict(lease.cursors)
    return True

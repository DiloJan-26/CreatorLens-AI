"""SQL publication fences for namespaces and points retired by an operator."""

from hashlib import sha256

from sqlalchemy import func, select

from app.db.models.account import UsageEvent


RETIRED_NAMESPACE = "operator_vector_retired_namespace"
RETIRED_POINT = "operator_vector_retired_point"
_PUBLICATION_LOCK = int.from_bytes(sha256(b"creatorlens-vector-retirement").digest()[:8], "big", signed=True)


def lock_vector_publications(session, *, retire=False):
    """Serialize retirement against link creation, even across project boundaries."""
    if session.get_bind().dialect.name == "postgresql":
        lock = func.pg_advisory_xact_lock if retire else func.pg_advisory_xact_lock_shared
        session.execute(select(lock(_PUBLICATION_LOCK)))


def check_vector_links(session, namespaces, points):
    """Call under the owning project's lock before writing vector links."""
    keys = sorted({f"{RETIRED_NAMESPACE}:{value}" for value in namespaces if value}
                  | {f"{RETIRED_POINT}:{value}" for value in points if value})
    if keys:
        lock_vector_publications(session)
    for offset in range(0, len(keys), 100):
        if session.scalar(select(UsageEvent.id).where(
            UsageEvent.event_key.in_(keys[offset:offset + 100]),
        ).limit(1)) is not None:
            raise ValueError("Retired vector links cannot be published.")

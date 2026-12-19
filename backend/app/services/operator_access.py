"""Private, verified operator identity and short-lived signed previews."""

from base64 import urlsafe_b64decode, urlsafe_b64encode
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
import hmac
import json
import logging
from uuid import UUID, uuid4

import jwt
from sqlalchemy import select

from app.core.access import current_principal
from app.core.config import get_settings, validate_verification_configuration
from app.core.failures import Failure
from app.core.identity import Principal, verifier
from app.core.logging import report_failure
from app.db.models.account import AppUser, RevokedSession
from app.db.session import database_session
from app.services.execution_authority import database_now


PREVIEW_SECONDS = 300
logger = logging.getLogger(__name__)


class OperatorDenied(RuntimeError):
    """A safe rejection code suitable for private command output."""


def diagnostic(code, *, exc=None, **fields):
    report_failure(logger, "operator." + code.lower(),
                   Failure(code, "operator", "maintenance", "Private maintenance evaluated."),
                   exc, level=logging.WARNING if exc else logging.INFO, **fields)


def canonical_id(value):
    try:
        identifier = str(UUID(value))
    except (TypeError, ValueError, AttributeError):
        raise OperatorDenied("INVALID_TARGET_ID") from None
    if identifier != value:
        raise OperatorDenied("INVALID_TARGET_ID")
    return identifier


@dataclass(frozen=True, slots=True)
class Operator:
    principal: Principal
    expires_at: int
    key: bytes = field(repr=False)
    database_binding: str

    @classmethod
    def authenticate(cls, bearer, *, preview_key: bytes | None = None):
        if current_principal.get() is not None:
            raise OperatorDenied("PRIVATE_CONTEXT_REQUIRED")
        settings = get_settings()
        if preview_key is None and settings.operator_preview_key:
            preview_key = settings.operator_preview_key.get_secret_value().encode()
        if not preview_key or len(preview_key) < 32:
            raise OperatorDenied("OPERATOR_PREVIEW_KEY_REQUIRED")
        validate_verification_configuration(settings)
        principal = verifier.verify(bearer, settings)
        # Signature and claims were checked above. Read the same token's expiration.
        expiry = int(jwt.decode(bearer, options={"verify_signature": False})["exp"])
        url = settings.sqlalchemy_database_url()
        if url is None:
            raise OperatorDenied("OPERATOR_DATABASE_REQUIRED")
        binding = hmac.new(preview_key, url.encode(), sha256).hexdigest()
        actor = cls(principal, expiry, preview_key, binding)
        with database_session() as session:
            actor.authorize(session)
        return actor

    def authorize(self, session):
        if current_principal.get() is not None:
            raise OperatorDenied("PRIVATE_CONTEXT_REQUIRED")
        row = session.execute(select(AppUser.role, AppUser.status).where(
            AppUser.id == self.principal.user_id,
        )).one_or_none()
        revoked = session.scalar(select(RevokedSession.id).where(RevokedSession.id == self.principal.session_id))
        if row is None or tuple(row) != ("admin", "active") or revoked is not None:
            raise OperatorDenied("OPERATOR_AUTHORIZATION_REQUIRED")
        if database_now(session).timestamp() >= self.expires_at:
            raise OperatorDenied("OPERATOR_SESSION_EXPIRED")

    def issue(self, action, target, fingerprint, now, *, selection=None):
        expiry = min(int(now.timestamp()) + PREVIEW_SECONDS, self.expires_at)
        claims = {"action": action, "target": target, "fingerprint": fingerprint, "expiry": expiry,
                  "actor": self.principal.user_id, "session": self.principal.session_id,
                  "database": self.database_binding, "id": str(uuid4()), "selection": selection}
        payload = urlsafe_b64encode(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()).decode()
        signature = hmac.new(self.key, payload.encode(), sha256).hexdigest()
        return {"preview": payload + "." + signature,
                "expires_at": datetime.fromtimestamp(expiry, UTC).isoformat()}

    def ticket(self, token, action, target):
        if not isinstance(token, str) or len(token) > 32000 or not token.isascii():
            raise OperatorDenied("INVALID_PREVIEW")
        payload, sep, signature = token.rpartition(".")
        if not sep or not hmac.compare_digest(hmac.new(self.key, payload.encode(), sha256).hexdigest(), signature):
            raise OperatorDenied("INVALID_PREVIEW")
        try:
            claims = json.loads(urlsafe_b64decode(payload))
            if (claims["action"], claims["target"], claims["actor"], claims["session"], claims["database"]) != (
                action, target, self.principal.user_id, self.principal.session_id, self.database_binding,
            ):
                raise OperatorDenied("PREVIEW_SCOPE_MISMATCH")
            return claims
        except (ValueError, TypeError, KeyError):
            raise OperatorDenied("INVALID_PREVIEW") from None


def require_fresh(session, ticket):
    if database_now(session).timestamp() >= ticket["expiry"]:
        raise OperatorDenied("PREVIEW_EXPIRED")

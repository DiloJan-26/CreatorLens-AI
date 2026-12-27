"""Durable prompt acceptance and response recovery for the streaming API."""

from dataclasses import dataclass
from datetime import UTC, timedelta
from hashlib import sha256
import json

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.access import owned_project
from app.core.config import get_settings
from app.core.failures import OperationalHTTPError
from app.db.models.account import AnalysisReservation, ProviderOperation, UsageEvent, UserEntitlement
from app.db.models.chat import ChatCitation, ChatMessage
from app.db.repositories._utils import utc_now
from app.db.repositories.chat_repository import ChatRepository
from app.models.chat import ChatStreamRequest
from app.services.account_usage import event, lock_entitlement


SUBMISSION_TIMEOUT_SECONDS = 180
BASELINE = "assistant_prompt_baseline"
ACCEPTED = "assistant_prompt_accepted"
RESULT = "assistant_prompt_result"


@dataclass(frozen=True)
class Submission:
    owner_id: str
    project_id: str
    key: str
    session_id: str
    user_message_id: str
    remaining: int
    accepted: bool
    result: dict | None = None


def _reject(status, code, message):
    raise OperationalHTTPError(status, message, code=code, subsystem="assistant", stage="prompt_acceptance")


def _lock_account(session, owner_id):
    if session.get_bind().dialect.name == "sqlite":
        # SQLite serializes writers. Take its write lock before reading the allowance.
        session.execute(update(UserEntitlement).where(UserEntitlement.user_id == owner_id)
                        .values(granted=UserEntitlement.granted))
    if lock_entitlement(session, owner_id) is None:
        _reject(403, "ASSISTANT_ACCOUNT_UNAVAILABLE", "Assistant account is unavailable.")


def _event(session, kind, reference, owner_id):
    return session.scalar(select(UsageEvent).where(
        UsageEvent.event_key == f"{kind}:{reference}", UsageEvent.user_id == owner_id,
    ))


def _legacy_count(project_id, owner_id):
    paid_reservations = select(ProviderOperation.reservation_id).where(
        ProviderOperation.user_id == owner_id, ProviderOperation.project_id == project_id,
        ProviderOperation.kind == "assistant",
    )
    reservation = select(AnalysisReservation.id).where(
        AnalysisReservation.user_id == owner_id, AnalysisReservation.project_id == project_id,
        AnalysisReservation.id.in_(paid_reservations),
    ).order_by(AnalysisReservation.created_at.desc(), AnalysisReservation.id.desc()).limit(1).scalar_subquery()
    return select(func.count()).select_from(ProviderOperation).where(
        ProviderOperation.reservation_id == reservation, ProviderOperation.kind == "assistant",
        ProviderOperation.user_id == owner_id, ProviderOperation.project_id == project_id,
    ).correlate(None).scalar_subquery()


def provider_submission_key(session, owner_id, project_id, key):
    """Authorize one provider admission under the caller's entitlement lock."""
    accepted = _event(session, ACCEPTED, key, owner_id)
    if accepted is None or accepted.reference_id != project_id or _read_result(
        session, accepted, owner_id, project_id, key,
    ) is not None:
        _reject(409, "ASSISTANT_SUBMISSION_INACTIVE", "This Assistant prompt is no longer running.")
    return sha256(f"assistant:{key}".encode()).hexdigest()


def _prompt_usage(session: Session, project_id: str, owner_id: str) -> tuple[int, int]:
    # Read the baseline and accepted count in one statement so the first
    # acceptance cannot be observed on only one side of the cutover.
    baseline = select(UsageEvent.details["paid_admissions"].as_integer()).where(
        UsageEvent.event_key == f"{BASELINE}:{project_id}", UsageEvent.user_id == owner_id,
    ).correlate(None).scalar_subquery()
    return session.execute(select(
        func.coalesce(baseline, _legacy_count(project_id, owner_id)), func.count(UsageEvent.id),
    ).where(
        UsageEvent.user_id == owner_id, UsageEvent.kind == ACCEPTED,
        UsageEvent.reference_id == project_id,
    )).one()


def prompt_remaining(session: Session, project_id: str, owner_id: str) -> int:
    legacy, used = _prompt_usage(session, project_id, owner_id)
    return max(0, get_settings().assistant_prompt_limit - legacy - used)


def accept_submission(session: Session, principal, project_id: str, request: ChatStreamRequest) -> Submission:
    question = request.message.strip()
    if request.submission_id is None:
        _reject(422, "ASSISTANT_SUBMISSION_ID_REQUIRED", "Refresh the app before sending an Assistant prompt.")
    if not question or request.session_id is not None and (not request.session_id.strip() or len(request.session_id) > 128):
        _reject(422, "ASSISTANT_INVALID_PROMPT", "Enter a prompt and use a valid chat session.")
    try:
        prompt_bytes = len(request.message.encode("utf-8"))
    except UnicodeEncodeError:
        _reject(422, "ASSISTANT_INVALID_PROMPT", "Enter a valid text prompt.")
    if prompt_bytes > (get_settings().provider_input_byte_limit or 65536):
        _reject(413, "ASSISTANT_PROMPT_TOO_LARGE", "The prompt exceeds the allowed input size.")
    owner_id = principal.user_id
    _lock_account(session, owner_id)
    owned_project(session, project_id, principal)
    key = f"{owner_id}:{request.submission_id}"
    fingerprint = sha256(json.dumps(
        [project_id, request.session_id, request.message, request.objective], ensure_ascii=True,
    ).encode()).hexdigest()
    previous = _event(session, ACCEPTED, key, owner_id)
    if previous:
        details = previous.details
        if previous.reference_id != project_id or details["fingerprint"] != fingerprint:
            _reject(409, "ASSISTANT_SUBMISSION_CONFLICT", "This submission ID is already bound to another prompt or session.")
        result = _read_result(session, previous, owner_id, project_id, key)
        return Submission(owner_id, project_id, key, details["session_id"], details["message_id"],
                          prompt_remaining(session, project_id, owner_id), False, result)

    legacy, used = _prompt_usage(session, project_id, owner_id)
    remaining = get_settings().assistant_prompt_limit - legacy - used
    if remaining <= 0:
        _reject(429, "ASSISTANT_PROMPT_LIMIT", "This comparison has no Assistant prompts remaining.")
    repo = ChatRepository(session)
    session_id = repo.create_session(project_id, request.session_id)["session_id"]
    message = repo.save_message(project_id, session_id, "user", question)
    if _event(session, BASELINE, project_id, owner_id) is None:
        event(session, owner_id, BASELINE, project_id, {"paid_admissions": legacy})
    session.add(UsageEvent(
        user_id=owner_id, event_key=f"{ACCEPTED}:{key}", kind=ACCEPTED, reference_id=project_id,
        details={"fingerprint": fingerprint, "session_id": session_id, "message_id": message["message_id"]},
        id=message["message_id"],
    ))
    return Submission(owner_id, project_id, key, session_id, message["message_id"], remaining - 1, True)


def _read_result(session, accepted, owner_id, project_id, key):
    record = _event(session, RESULT, key, owner_id)
    if record is None:
        created = accepted.created_at
        if utc_now() - created.replace(tzinfo=created.tzinfo or UTC) < timedelta(seconds=SUBMISSION_TIMEOUT_SECONDS):
            return None
        result = {"status": "failed", "error": {
            "code": "ASSISTANT_INTERRUPTED", "message": "The previous response was interrupted.",
        }}
        event(session, owner_id, RESULT, key, result)
        return result
    result = record.details
    if result.get("message_id"):
        message = session.get(ChatMessage, result["message_id"])
        if message is None or message.project_id != project_id or message.session_id != accepted.details["session_id"]:
            return {"status": "failed", "error": {"message": "This conversation was deleted."}}
        result = {**result, "answer": message.content, "citations": response_citations(session, [message.id], [record])[message.id]}
    return result


def record_result(session, submission: Submission, *, answer="", citations=(), error=None, partial=False):
    _lock_account(session, submission.owner_id)
    if _event(session, RESULT, submission.key, submission.owner_id) is not None:
        return False
    repo = ChatRepository(session)
    status = ("partial" if error or partial else "complete") if answer else "failed"
    details = {"status": status}
    if error:
        details["error"] = error
    if answer and repo.get_session(submission.project_id, submission.session_id):
        message = repo.save_message(submission.project_id, submission.session_id, "assistant", answer)
        repo.save_citations(message_id=message["message_id"], project_id=submission.project_id,
                            session_id=submission.session_id, citations=citations)
        details["message_id"] = message["message_id"]
        details["citation_metadata"] = [{k: v for k, v in item.items() if k != "text"} for item in citations]
    elif answer:
        details = {"status": "failed", "error": {"message": "This conversation was deleted."}}
    event(session, submission.owner_id, RESULT, submission.key, details)
    return bool(details.get("message_id")) or not answer


def response_citations(session, message_ids, terminal_records):
    if not message_ids:
        return {}
    rows = session.scalars(select(ChatCitation).where(ChatCitation.message_id.in_(message_ids))).all()
    excerpts = {(row.message_id, row.citation_label): row.text for row in rows}
    return {record.details["message_id"]: [
        {**item, "text": excerpts[(record.details["message_id"], item["citation_label"])]}
        for item in record.details.get("citation_metadata", ())
        if excerpts.get((record.details["message_id"], item["citation_label"])) is not None
    ] for record in terminal_records if record.details.get("message_id") in message_ids}

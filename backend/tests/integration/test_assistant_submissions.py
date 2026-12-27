import asyncio
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models.account import AnalysisReservation, AppUser, ProviderOperation, UsageEvent, UserEntitlement
from app.db.models.chat import ChatMessage
from app.db.models.project import Project
from app.db.repositories._utils import utc_now
from app.models.chat import ChatStreamRequest
from app.rag import chat_service
from app.services import chat_submissions as submissions


def prepare(session, *, legacy=0):
    owner, project, reservation = [str(uuid4()) for _ in range(3)]
    session.add(AppUser(id=owner))
    session.flush()
    session.add(UserEntitlement(user_id=owner, granted=5))
    session.add(Project(
        id=project, owner_user_id=owner, content_1_url="first", content_2_url="second",
        content_1_platform="youtube", content_2_platform="youtube", status="ready", created_at=utc_now(), updated_at=utc_now(),
    ))
    session.add(AnalysisReservation(id=reservation, user_id=owner, project_id=project,
                                    idempotency_key=str(uuid4()), fingerprint="fixture", state="completed"))
    session.flush()
    for i in range(legacy):
        session.add(ProviderOperation(
            id=str(uuid4()), user_id=owner, project_id=project, reservation_id=reservation,
            kind="assistant", attempt=i+1, state="completed", ceiling_usd=Decimal(".05"),
        ))
    session.flush()
    return SimpleNamespace(user_id=owner), project


def request(message, **kwargs):
    return ChatStreamRequest(message=message, submission_id=uuid4(), **kwargs)


@pytest.mark.parametrize("legacy", [0, 1, 2])
def test_allowance_shared_between_sessions_and_legacy_count_frozen(db_session, legacy):
    owner, project = prepare(db_session, legacy=legacy)
    initial = request("Compare views and like rate. What is RAG?")
    first = submissions.accept_submission(db_session, owner, project, initial)
    assert first.remaining == 19 - legacy
    assert submissions.accept_submission(db_session, owner, project, initial).accepted is False
    with pytest.raises(HTTPException) as collision:
        submissions.accept_submission(db_session, owner, project, initial.model_copy(update={"message": "Different"}))
    assert collision.value.status_code == 409
    with pytest.raises(HTTPException) as wrong_session:
        submissions.accept_submission(db_session, owner, project, initial.model_copy(update={"session_id": "other"}))
    assert wrong_session.value.status_code == 409
    for remaining in reversed(range(19 - legacy)):
        result = submissions.accept_submission(db_session, owner, project, request("What is RAG?"))
        assert result.remaining == remaining
        assert result.session_id != first.session_id
    with pytest.raises(HTTPException) as exhausted:
        submissions.accept_submission(db_session, owner, project, request("Which video has more views?"))
    assert exhausted.value.status_code == 429
    assert submissions.prompt_remaining(db_session, project, owner.user_id) == 0
    assert db_session.scalar(select(func.count()).select_from(ChatMessage)) == 20 - legacy
    assert db_session.scalar(select(func.count()).select_from(UsageEvent).where(UsageEvent.kind == submissions.BASELINE)) == 1


def test_rejected_submissions_and_transaction_rollback_are_free(db_session):
    owner, project = prepare(db_session)
    db_session.commit()
    stranger, _ = prepare(db_session)
    db_session.commit()
    with pytest.raises(HTTPException) as invalid:
        submissions.accept_submission(db_session, owner, project, request(" "))
    assert invalid.value.status_code == 422
    with pytest.raises(HTTPException) as unauthorized:
        submissions.accept_submission(db_session, stranger, project, request("Where is the evidence?"))
    assert unauthorized.value.status_code == 404
    prompt = request("What is RAG?")
    assert submissions.accept_submission(db_session, owner, project, prompt).remaining == 19
    db_session.rollback()
    assert db_session.scalar(select(func.count()).select_from(ChatMessage)) == 0
    assert submissions.prompt_remaining(db_session, project, owner.user_id) == 20
    assert submissions.accept_submission(db_session, owner, project, prompt).accepted


def test_legacy_usage_survives_newer_reservation_with_no_assistant_calls(db_session):
    owner, project = prepare(db_session, legacy=2)
    db_session.add(AnalysisReservation(
        id=str(uuid4()), user_id=owner.user_id, project_id=project, idempotency_key=str(uuid4()),
        fingerprint="fixture", state="completed",
    ))
    db_session.flush()
    assert submissions.prompt_remaining(db_session, project, owner.user_id) == 18
    assert submissions.accept_submission(db_session, owner, project, request("What is RAG?")).remaining == 17


@pytest.mark.parametrize("failed", [False, True])
def test_stream_replay_does_not_process_again(db_session, monkeypatch, failed):
    from contextlib import contextmanager

    @contextmanager
    def database(**kwargs):
        yield db_session

    async def pipeline(project_id, payload, *, submission):
        calls.append(payload.submission_id)
        if failed:
            yield chat_service.sse_event("error", {"message": "Synthetic timeout."})
        else:
            yield chat_service.sse_event("token", {"text": "Verified answer."})
            yield chat_service.sse_event("citations", {"citations": [{
                "citation_label": "Video source", "text": "A verified passage.", "platform": "youtube",
                "source_type": "transcript", "slot": "content_1", "start_time": 1.234, "end_time": 2.456,
            }]})
            yield chat_service.sse_event("done", {"status": "complete"})

    async def collect(turn):
        return "".join([item async for item in chat_service.stream_submission(turn, prompt)])

    calls = []
    owner, project = prepare(db_session)
    prompt = request("What is RAG?")
    initial = submissions.accept_submission(db_session, owner, project, prompt)
    monkeypatch.setattr(chat_service, "database_session", database)
    monkeypatch.setattr(chat_service, "stream_chat_answer", pipeline)
    async def run():
        async def in_fixture_thread(callback):
            return callback()

        monkeypatch.setattr(chat_service, "to_thread", SimpleNamespace(run_sync=in_fixture_thread))
        running = submissions.accept_submission(db_session, owner, project, prompt)
        assert '"status": "running"' in await collect(running)
        first = await collect(initial)
        replay = await collect(submissions.accept_submission(db_session, owner, project, prompt))
        return first, replay

    first, replay = asyncio.run(run())
    expected = "Synthetic timeout." if failed else "Verified answer."
    assert expected in first and expected in replay
    if not failed:
        assert '"start_time": 1.234' in replay and "A verified passage." in replay
    assert calls == [prompt.submission_id]
    assert submissions.prompt_remaining(db_session, project, owner.user_id) == 19


def test_configured_limit_changes_preserve_existing_prompt_and_legacy_usage(db_session, monkeypatch):
    from app.core.config import Settings

    owner, project = prepare(db_session, legacy=2)
    monkeypatch.setenv("ASSISTANT_PROMPT_LIMIT", "5")
    def configured():
        return Settings(_env_file=None)
    monkeypatch.setattr(submissions, "get_settings", configured)
    prompts = [request("Compare both metrics. What is RAG?") for _ in range(3)]
    for prompt in prompts:
        assert submissions.accept_submission(db_session, owner, project, prompt).accepted
    assert submissions.prompt_remaining(db_session, project, owner.user_id) == 0
    monkeypatch.setenv("ASSISTANT_PROMPT_LIMIT", "20")
    replay = submissions.accept_submission(db_session, owner, project, prompts[0])
    assert not replay.accepted and replay.remaining == 15
    monkeypatch.setenv("ASSISTANT_PROMPT_LIMIT", "4")
    with pytest.raises(HTTPException) as exhausted:
        submissions.accept_submission(db_session, owner, project, request("Compare views"))
    assert exhausted.value.status_code == 429
    monkeypatch.setenv("ASSISTANT_PROMPT_LIMIT", "7")
    for remaining in (1, 0):
        assert submissions.accept_submission(db_session, owner, project, request("Compare views")).remaining == remaining
    with pytest.raises(HTTPException) as exhausted:
        submissions.accept_submission(db_session, owner, project, request("Compare views"))
    assert exhausted.value.status_code == 429
    assert db_session.scalar(select(UsageEvent).where(UsageEvent.kind == submissions.BASELINE)).details == {"paid_admissions": 2}


def verify_assistant_submission_races(engine):
    with Session(engine) as session:
        owner, project = prepare(session, legacy=17)
        session.commit()
    repeated = request("What is RAG?")
    barrier = Barrier(6)

    def attempt(prompt):
        barrier.wait(timeout=10)
        with Session(engine) as session, session.begin():
            try:
                return submissions.accept_submission(session, owner, project, prompt)
            except HTTPException as exc:
                return exc.status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(attempt, [repeated, repeated, *(request("Compare views") for _ in range(4))]))
    assert sum(isinstance(value, submissions.Submission) and value.accepted for value in results) == 3
    assert results[0] == results[1] == 429 or any(
        isinstance(value, submissions.Submission) and not value.accepted for value in results[:2]
    )
    with Session(engine) as session:
        assert submissions.prompt_remaining(session, project, owner.user_id) == 0
        assert session.scalar(select(func.count()).select_from(ChatMessage).where(ChatMessage.project_id == project)) == 3

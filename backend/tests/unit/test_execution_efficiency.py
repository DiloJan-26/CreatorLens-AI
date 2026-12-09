from threading import Event, get_ident
from types import SimpleNamespace

import anyio
from anyio import wait_all_tasks_blocked
import pytest

from app.core.access import current_principal
from app.models.chat import ChatStreamRequest
from app.rag import chat_service, retrieval_service
from app.rag.context_builder import RagContextValidationError
from app.rag.index_compatibility import IndexCompatibility
from app.schemas.retrieval import RetrievalMode


def test_comparative_retrieval_reuses_only_the_identical_vector(monkeypatch):
    embedded, searches = [], []

    def embed(query):
        embedded.append(query)
        return [float(len(embedded))]

    def search(**kwargs):
        searches.append(kwargs)
        return [kwargs["slot"]]

    monkeypatch.setattr(retrieval_service, "embed_query", embed)
    monkeypatch.setattr(retrieval_service, "search_project_chunks", search)
    first = IndexCompatibility("first", "version-1", 1)
    second = IndexCompatibility("second", "version-2", 1)
    common = dict(project_id="owned", query="same input", top_k=3, platform="youtube",
                  slot=None, source_type="transcript", point_ids=["one", "two"])

    result = retrieval_service._semantic_results(
        **common, mode=RetrievalMode.STRATEGY_RECOMMENDATION, compatibility=first,
    )
    assert result == ["content_1", "content_2", None]
    assert embedded == ["same input", "same input strengths weaknesses hook caption CTA"]
    assert [search["query_vector"] for search in searches] == [[1.0], [1.0], [2.0]]
    assert all(search["compatibility"] == first and search["project_id"] == "owned"
               and search["point_ids"] == ["one", "two"] and search["source_type"] == "transcript"
               for search in searches)

    retrieval_service._semantic_results(
        **{**common, "project_id": "other"}, mode=RetrievalMode.BALANCED_COMPARE, compatibility=second,
    )
    assert embedded[-1] == "same input" and len(embedded) == 3
    assert [search["query_vector"] for search in searches[-2:]] == [[3.0], [3.0]]
    assert all(search["compatibility"] == second and search["project_id"] == "other" for search in searches[-2:])


@pytest.mark.parametrize("cancel", [None, "queued", "active"])
def test_sse_context_runs_off_loop_with_bounded_scoped_work(monkeypatch, cancel):
    loop_thread = get_ident()
    release = Event()
    calls = []
    events = {}

    def context(*, project_id, session_id, **kwargs):
        assert get_ident() != loop_thread
        assert current_principal.get() == project_id
        assert session_id == f"session-{project_id}"
        calls.append(project_id)
        if project_id == "one":
            anyio.from_thread.run_sync(started.set)
            assert release.wait(3)
            if cancel == "active":
                return object()  # The cancelled stream must not consume this result.
        raise RagContextValidationError(f"controlled failure for {project_id}")

    monkeypatch.setattr(chat_service, "build_rag_context", context)
    monkeypatch.setattr(chat_service, "create_or_get_session",
                        lambda *, project_id, session_id: SimpleNamespace(session_id=f"session-{project_id}"))
    monkeypatch.setattr(chat_service, "get_recent_messages", lambda **kwargs: [])
    monkeypatch.setattr(chat_service, "add_message", lambda **kwargs: None)
    monkeypatch.setattr(chat_service, "fail_llm_run", lambda *args, **kwargs: None)
    monkeypatch.setattr(chat_service, "get_llm", lambda **kwargs: pytest.fail("provider configuration should not run"))

    async def collect(project_id, *, task_status=anyio.TASK_STATUS_IGNORED):
        token = current_principal.set(project_id)
        try:
            with anyio.CancelScope() as cancel_scope:
                task_status.started(cancel_scope)
                request = ChatStreamRequest(message="Explain the source.")
                events[project_id] = [event async for event in chat_service.stream_chat_answer(project_id, request)]
        finally:
            current_principal.reset(token)

    async def scenario():
        nonlocal started
        started = anyio.Event()
        async with anyio.create_task_group() as group:
            active = await group.start(collect, "one")
            await started.wait()
            waiting = await group.start(collect, "two")
            try:
                await wait_all_tasks_blocked()
                assert calls == ["one"]
                if cancel:
                    (waiting if cancel == "queued" else active).cancel()
                    await wait_all_tasks_blocked()
                    assert calls == ["one"]
            finally:
                release.set()

    started = None
    anyio.run(scenario)
    assert calls == (["one"] if cancel == "queued" else ["one", "two"])
    expected_streams = {None: {"one", "two"}, "queued": {"one"}, "active": {"two"}}
    assert set(events) == expected_streams[cancel]
    assert all(any(f"controlled failure for {project}" in event for event in stream)
               for project, stream in events.items())

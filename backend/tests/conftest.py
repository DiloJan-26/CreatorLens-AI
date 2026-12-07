from copy import deepcopy
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db.base import Base
import app.db.models  # noqa: F401


FIXTURE_DIRECTORY = Path(__file__).parent / "fixtures"


@pytest.fixture
def comparison_project_fixture() -> dict[str, object]:
    fixture_path = FIXTURE_DIRECTORY / "comparison_project.json"
    payload = json.loads(fixture_path.read_text(encoding="utf-8"))
    return deepcopy(payload)


@pytest.fixture
def db_session() -> Session:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
        session.rollback()
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture(autouse=True)
def block_external_provider_network(monkeypatch):
    """Normal tests cannot reach external Python HTTP providers; disposable DBs remain loopback-only."""
    import socket
    connect = socket.socket.connect
    resolve = socket.getaddrinfo
    allowed = {'localhost', '127.0.0.1', '::1', None}
    def safe_connect(sock, address):
        if isinstance(address, tuple) and address[0] not in allowed:
            raise RuntimeError('Tests prohibit external provider connections.')
        return connect(sock, address)
    def safe_resolve(host, *args, **kwargs):
        if host not in allowed:
            raise RuntimeError('Tests prohibit external provider DNS resolution.')
        return resolve(host, *args, **kwargs)
    monkeypatch.setattr(socket.socket, 'connect', safe_connect)
    monkeypatch.setattr(socket, 'getaddrinfo', safe_resolve)


@pytest.fixture
def offline_embedding_budget(monkeypatch):
    """Exercise token policy without downloading or loading an ONNX model."""
    import re
    from types import SimpleNamespace

    from app.services import embedding_service

    class StubTokenizer:
        def encode(self, text, *, add_special_tokens):
            count = len(re.findall(r"\w{1,4}|[^\w\s]", text)) + (2 if add_special_tokens else 0)
            return SimpleNamespace(ids=range(count))

    budget = embedding_service.EmbeddingTokenBudget(StubTokenizer(), 512)
    monkeypatch.setattr(embedding_service, "_get_runtime", lambda: SimpleNamespace(budget=budget))
    return budget


@pytest.fixture
def offline_vector_index(monkeypatch, offline_embedding_budget):
    """Real in-memory Qdrant with deterministic vectors and a disposable SQL boundary."""
    from copy import deepcopy
    from types import SimpleNamespace

    from qdrant_client import QdrantClient

    from app.rag import chunk_builder, indexing_service, retrieval_service
    from app.rag.index_compatibility import IndexCompatibility, SourceSnapshot
    from app.services import qdrant_service

    project_id = "fixture-project"
    compatibility = IndexCompatibility("fixture-model", "index-v1:fixture", 2)
    chunks = [chunk_builder._make_chunk(
        project_id=project_id, content_id="fixture-content", slot="content_1",
        platform="youtube", source_type=source, chunk_index=index, text=text,
        citation_label=source.title(), evidence_revision="fixture-revision",
    ) for index, (source, text) in enumerate([
        ("metadata", "Recorded views: 250"), ("description", "A guide to planning captions"),
    ])]
    sql = []
    embeddings = []
    publications = []
    client = QdrantClient(":memory:")
    state = SimpleNamespace(
        project_id=project_id, compatibility=compatibility, chunks=chunks,
        sql=sql, embeddings=embeddings, publications=publications, client=client,
        snapshot=SourceSnapshot(
            {("fixture-content", "content_1", "youtube"): "fixture-revision"}, "sources-1",
            {("fixture-content", "content_1", "youtube"): {
                "platform": "youtube", "slot": "content_1",
                "description": "A guide to planning captions", "transcript_available": False,
            }},
        ),
    )

    def publish(project_id, chunks, expected):
        if sql != expected:
            return False
        publications.append(project_id)
        sql[:] = [chunk.model_dump() for chunk in chunks]
        return True

    def embed(texts):
        embeddings.extend(texts)
        return [[0.3, 0.4] for _ in texts]

    monkeypatch.setattr(IndexCompatibility, "current", classmethod(lambda cls: state.compatibility))
    for module in (indexing_service, retrieval_service):
        monkeypatch.setattr(module, "get_project_record", lambda _: {"id": project_id})
        monkeypatch.setattr(module, "get_rag_chunks", lambda *_: deepcopy(sql))
        monkeypatch.setattr(module, "read_source_snapshot", lambda _: state.snapshot)
        monkeypatch.setattr(module, "is_qdrant_configured", lambda: True)
    monkeypatch.setattr(indexing_service, "build_project_chunks", lambda _: deepcopy(chunks))
    monkeypatch.setattr(indexing_service, "publish_rag_index", publish)
    monkeypatch.setattr(indexing_service, "embed_texts", embed)
    monkeypatch.setattr(indexing_service, "update_project_embedding_observation", lambda *_, **__: None)
    monkeypatch.setattr(retrieval_service, "embed_query", lambda _: [0.3, 0.4])
    monkeypatch.setattr(retrieval_service, "start_retrieval_run", lambda **_: None)
    monkeypatch.setattr(retrieval_service, "complete_retrieval_run", lambda *_, **__: None)
    monkeypatch.setattr(retrieval_service, "fail_retrieval_run", lambda *_, **__: None)
    monkeypatch.setattr(qdrant_service, "get_qdrant_client", lambda: client)
    yield state
    client.close()

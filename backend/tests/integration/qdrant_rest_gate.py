"""Explicit CI gate for the pinned Qdrant server, REST SDK and disposable PostgreSQL."""

from argparse import Namespace
from dataclasses import replace
from importlib.metadata import version
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

from alembic import command
from alembic.config import Config
import httpx
import pytest
from qdrant_client.http.exceptions import UnexpectedResponse
from qdrant_client.models import PointStruct
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.core.config import Settings

# Disable developer dotenv before importing the worker graph.
Settings.model_config["env_file"] = None

from app.db.models.account import ProviderOperation, UsageEvent, UserEntitlement  # noqa: E402
from app.db.repositories import storage_repository as storage  # noqa: E402
from app.models.rag import OwnedIndexChunk, RetrieveRequest  # noqa: E402
from app.rag import index_compatibility as contract, indexing_service, retrieval_service  # noqa: E402
from app.schemas.retrieval import RetrievalMode  # noqa: E402
from app.services import embedding_service, execution_authority as authority, execution_recovery as recovery  # noqa: E402
from app.services import qdrant_service as vectors, vector_maintenance  # noqa: E402
from app.services.hash_service import hash_chunk  # noqa: E402
from app.workers import indexing_tasks, job_runtime  # noqa: E402
from tests.extraction_receipt_fixtures import PRODUCTION_READBACK_TIMESTAMP, PRODUCTION_TIMESTAMP  # noqa: E402
from tests.unit.test_bounded_extraction import owned, unclaimed  # noqa: E402, F401
from tests.unit.test_execution_authority import local_boundaries  # noqa: E402, F401
from tests.unit.test_execution_recovery import recovery_clock  # noqa: E402, F401
from tests.unit.test_indexing_reliability import prepare_index_work  # noqa: E402

URL = "http://127.0.0.1:6333"
TEST_DB = "postgresql+psycopg://creatorlens_test:creatorlens_test@127.0.0.1:5432/creatorlens_test"
DIMENSION = 384
FIXTURE_VECTOR = [3.0, 4.0] + [0.0] * (DIMENSION - 2)
COMPATIBILITY = contract.IndexCompatibility("fixture-embedding", "index-v1:fixture", DIMENSION)


@pytest.fixture
def rest_collection(monkeypatch):
    if os.environ.get("CREATORLENS_QDRANT_TEST_URL") != URL:
        pytest.fail("The REST gate requires the disposable loopback Qdrant service.")
    assert version("qdrant-client") == "1.19.0"
    config = Settings(_env_file=None, QDRANT_URL=URL, QDRANT_API_KEY=None,
                      QDRANT_COLLECTION=f"creatorlens_test_{uuid4().hex}",
                      EMBEDDING_MODEL_NAME="BAAI/bge-small-en-v1.5")
    for module in (vectors, indexing_service, retrieval_service, embedding_service):
        monkeypatch.setattr(module, "get_settings", lambda: config)
    client = vectors.get_qdrant_client()
    collection_created = False
    try:
        assert client.info().version == "1.19.1"
        monkeypatch.setattr(vectors, "get_qdrant_client", lambda: client)
        vectors.ensure_qdrant_collection(DIMENSION)
        collection_created = True
        yield client, config.qdrant_collection
    finally:
        try:
            if collection_created:
                client.delete_collection(config.qdrant_collection)
        finally:
            client.close()


@pytest.fixture
def db_session():
    if os.environ.get("TEST_DATABASE_URL") != TEST_DB or os.environ.get("DATABASE_URL"):
        pytest.fail("The REST gate requires the disposable loopback PostgreSQL service.")
    engine = create_engine(TEST_DB)
    schema = f"rest_index_{uuid4().hex}"
    root = Path(__file__).resolve().parents[2]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    config.cmd_opts = Namespace(x=["database=test"])
    try:
        with engine.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {schema}"))
        with engine.connect() as connection:
            connection.execute(text(f"SET search_path TO {schema}"))
            connection.commit()
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            with Session(connection) as session:
                yield session
    finally:
        with engine.begin() as connection:
            connection.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        engine.dispose()


def _manifest(count, compatibility=COMPATIBILITY, *, transcript_end=116.759):
    project, content = str(uuid4()), str(uuid4())
    namespace = authority.execution_publication_id(str(uuid4()), 2)
    revision = "fixture-revision"
    snapshot = contract.SourceSnapshot({(content, "content_1", "youtube"): revision}, "fixture-snapshot")
    chunks = []
    for index in range(count):
        value = f"Synthetic caption guidance, passage {index}."
        digest = hash_chunk(value)
        chunks.append(OwnedIndexChunk(
            chunk_id=str(uuid4()), project_id=project, content_id=content, slot="content_1",
            platform="youtube", source_type="transcript" if index % 2 else "metadata",
            chunk_index=index, start_time=58.92 if index % 2 else None,
            end_time=transcript_end if index % 2 else None, title="Synthetic test", creator=None,
            text=value, evidence_revision=revision, content_hash="fixture-content-hash",
            chunk_hash=digest, embedding_hash=compatibility.embedding_hash(digest, revision),
            citation_label="Synthetic citation", embedding_model_name=compatibility.model,
            embedding_model_version=compatibility.version, publication_id=namespace,
        ))
    point_ids = contract.manifest_point_ids([contract.point_payload(chunk) for chunk in chunks], snapshot)
    for chunk in chunks:
        chunk.qdrant_point_id = point_ids[chunk.chunk_id]
    return chunks


def _verify(chunks, compatibility=COMPATIBILITY, update=None):
    stats = vectors.ReadbackDiagnostics(
        "rest_roundtrip", len(chunks), compatibility.dimension,
        upsert_status=update.status.value if update is not None else None,
    )
    accepted = vectors.read_compatible_vectors(
        [chunk.model_dump() for chunk in chunks], compatibility, diagnostics=stats,
    )
    return accepted, stats


@pytest.mark.parametrize("sent", [PRODUCTION_TIMESTAMP, PRODUCTION_READBACK_TIMESTAMP])
def test_rest_production_timestamp_representation(rest_collection, sent):
    client, collection = rest_collection
    _, transcript = _manifest(2, transcript_end=sent)
    point_id = transcript.qdrant_point_id
    update = vectors.upsert_chunk_vectors([transcript], [FIXTURE_VECTOR])
    assert update.status.value == "completed"
    [point] = client.retrieve(collection, [point_id], with_payload=True, with_vectors=False)
    actual = point.payload["end_time"]
    assert type(actual) is float
    print(f"Timestamp REST round trip: sent={sent!r} ({sent.hex()}), returned={actual!r} ({actual.hex()})")
    assert actual in (PRODUCTION_TIMESTAMP, PRODUCTION_READBACK_TIMESTAMP)
    accepted, stats = _verify([transcript], update=update)
    assert set(accepted) == {point_id} and not stats.rejections, stats.summary()

    client.set_payload(collection, {"end_time": sent + 1}, [point_id], wait=True)
    accepted, stats = _verify([transcript])
    assert not accepted and stats.rejections == {"mismatched_payload_values": 1}


def test_rest_roundtrip_multiple_batches_and_scoped_maintenance(rest_collection, monkeypatch):
    client, collection = rest_collection
    chunks = _manifest(34)
    assert set(vectors.FILTER_PAYLOAD_FIELDS).issubset(client.get_collection(collection).payload_schema)
    update = vectors.upsert_chunk_vectors(chunks, [FIXTURE_VECTOR] * len(chunks))
    assert update.status.value == "completed"
    accepted, stats = _verify(chunks, update=update)
    expected_ids = {chunk.qdrant_point_id for chunk in chunks}
    assert set(accepted) == expected_ids, stats.summary()
    assert stats.batch == 2 and stats.requested_points == stats.returned_points == 34
    assert stats.rejections == {}
    assert all(str(UUID(point_id, version=5)) == point_id for point_id in accepted)
    for vector in accepted.values():
        assert vector[:2] == pytest.approx([0.6, 0.8], abs=1e-7)
        assert len(vector) == DIMENSION and all(value == 0.0 for value in vector[2:])

    first = chunks[0]
    scope = {"collection": collection, "project_id": first.project_id, "publication_id": first.publication_id}
    rows, _ = client.scroll(collection, scroll_filter=vector_maintenance._scope_filter(scope),
                            with_payload=True, with_vectors=False, limit=40)
    assert {str(row.id) for row in rows} == expected_ids
    fetched = {str(row.id): row.payload for row in rows}
    assert fetched[first.qdrant_point_id]["creator"] is None
    assert fetched[first.qdrant_point_id]["end_time"] is None
    assert fetched[chunks[1].qdrant_point_id]["start_time"] == 58.92
    assert fetched[chunks[1].qdrant_point_id]["end_time"] == 116.759
    matches = vectors.search_project_chunks(
        first.project_id, FIXTURE_VECTOR, slot="content_1", compatibility=COMPATIBILITY,
        point_ids=[first.qdrant_point_id],
    )
    assert [match["point_id"] for match in matches] == [first.qdrant_point_id]

    foreign = _manifest(1)[0]
    vectors.upsert_chunk_vectors([foreign], [FIXTURE_VECTOR])
    lease = object()
    monkeypatch.setattr(vector_maintenance.coordination, "active", lambda submitted: submitted is lease)
    outcome = vector_maintenance._delete_and_verify(client, scope, [first.qdrant_point_id, foreign.qdrant_point_id], lease)
    assert outcome["acknowledgement"] == "completed"
    assert outcome["confirmed_absent"] == [first.qdrant_point_id]
    assert outcome["unconfirmed_ids"] == [foreign.qdrant_point_id]
    remaining = client.retrieve(collection, [foreign.qdrant_point_id], with_payload=False, with_vectors=False)
    assert [str(row.id) for row in remaining] == [foreign.qdrant_point_id]


def test_rest_rejects_missing_points_and_mismatched_payloads(rest_collection):
    client, collection = rest_collection
    changes = {
        "project_id": str(uuid4()),
        "content_id": str(uuid4()),
        "content_hash": "wrong-hash",
        "embedding_hash": "wrong-embedding",
        "embedding_model_version": "wrong-version",
        "evidence_revision": "wrong-revision",
        "publication_id": str(uuid4()),
        "source_type": "description",
    }
    chunks = _manifest(len(changes) + 4)
    missing, wrong_id, missing_key, valid, *invalid = chunks
    vectors.upsert_chunk_vectors(chunks[2:], [FIXTURE_VECTOR] * (len(chunks) - 2))
    client.upsert(collection, wait=True, points=[PointStruct(
        id=str(uuid4()), payload=contract.point_payload(wrong_id), vector=FIXTURE_VECTOR,
    )])
    shortened_payload = contract.point_payload(missing_key)
    del shortened_payload["project_id"]
    client.overwrite_payload(collection, shortened_payload, [missing_key.qdrant_point_id], wait=True)
    for chunk, (key, value) in zip(invalid, changes.items(), strict=True):
        client.set_payload(collection, {key: value}, [chunk.qdrant_point_id], wait=True)

    accepted, stats = _verify(chunks)
    assert set(accepted) == {valid.qdrant_point_id}, stats.summary()
    assert not vectors.index_points_present([chunk.model_dump() for chunk in chunks], COMPATIBILITY)
    assert stats.rejections == {
        "missing_expected_id": 2, "missing_payload_fields": 1, "mismatched_payload_values": len(changes),
    }
    assert not client.retrieve(collection, [missing.qdrant_point_id, wrong_id.qdrant_point_id])


def test_rest_rejects_wrong_dimension_and_non_finite_vector(rest_collection):
    client, collection = rest_collection
    chunk = _manifest(1)[0]
    with pytest.raises(UnexpectedResponse) as error:
        vectors.upsert_chunk_vectors([chunk], [[1.0, 2.0]])
    assert 400 <= error.value.status_code < 500
    non_finite = [float("nan")] + FIXTURE_VECTOR[1:]
    assert not vectors.valid_vector(non_finite, DIMENSION)
    body = {"points": [{"id": chunk.qdrant_point_id, "vector": non_finite}]}
    response = httpx.put(f"{URL}/collections/{collection}/points?wait=true",
                         content=json.dumps(body), headers={"Content-Type": "application/json"},
                         timeout=10, trust_env=False)
    assert 400 <= response.status_code < 500
    assert not client.retrieve(collection, [chunk.qdrant_point_id])


def test_postgres_recovery_publishes_current_namespace_and_consumes_once(
    rest_collection, db_session, owned, recovery_clock, offline_embedding_budget, monkeypatch,
):
    client, collection = rest_collection
    principal, project, reservation, job, settings = prepare_index_work(db_session, owned, monkeypatch)
    monkeypatch.setattr(contract.IndexCompatibility, "current", classmethod(lambda cls: COMPATIBILITY))
    monkeypatch.setattr(indexing_service, "embed_texts", lambda texts: [FIXTURE_VECTOR] * len(texts))
    monkeypatch.setattr(indexing_service, "update_project_embedding_observation", storage.update_project_embedding_observation)
    original_upsert = vectors.upsert_chunk_vectors

    with monkeypatch.context() as partial:
        partial.setattr(indexing_service, "upsert_chunk_vectors",
                         lambda chunks, embeddings: original_upsert(chunks[:1], embeddings[:1]))
        with pytest.raises(job_runtime.WorkerTaskFailedError, match="local recovery"):
            indexing_tasks.index_project_task.run(job.id)
    stale = authority.ExecutionClaim(job.id, project, reservation.id, principal.user_id, "index",
                                     job.execution_generation, job.extraction_generation)
    assert job.error_code == "INDEX_VERIFICATION_FAILED"
    assert job.index_publication_digest is None and storage.get_rag_chunks(project) == []
    assert reservation.state == "processing"
    old_points, _ = client.scroll(collection, limit=10, with_payload=True, with_vectors=False)
    assert len(old_points) == 1 and old_points[0].payload["publication_id"] == stale.publication_id
    assert recovery.recover_job(job.id, settings=settings).action == "index_requeued"
    with authority.execution_scope(stale), pytest.raises(authority.ExecutionRejected):
        storage.publish_rag_index(project, [], [])

    def verify_namespace_on_publish(project_id, chunks, expected):
        active = authority.current_execution.get()
        with authority.execution_scope(replace(active, user_id=str(uuid4()))), pytest.raises(authority.ExecutionRejected):
            storage.publish_rag_index(project_id, chunks, expected)
        wrong_namespace = [chunk.model_copy(update={"publication_id": stale.publication_id}) for chunk in chunks]
        with pytest.raises(authority.ExecutionRejected) as invalid:
            storage.publish_rag_index(project_id, wrong_namespace, expected)
        assert invalid.value.failure.code == "EXECUTION_PUBLICATION_MISMATCH"
        assert storage.get_rag_chunks(project_id) == expected
        return storage.publish_rag_index(project_id, chunks, expected)

    monkeypatch.setattr(indexing_service, "publish_rag_index", verify_namespace_on_publish)
    assert indexing_tasks.index_project_task.run(job.id)["status"] == "PARTIAL_READY"
    published = storage.get_rag_chunks(project)
    namespace = authority.execution_publication_id(job.id, stale.generation + 1)
    assert published and job.index_publication_digest and reservation.state == "completed"
    assert {row["publication_id"] for row in published} == {namespace}
    assert str(old_points[0].id) not in {row["qdrant_point_id"] for row in published}
    assert client.retrieve(collection, [str(old_points[0].id)])

    for name in ("get_project_record", "get_rag_chunks"):
        monkeypatch.setattr(retrieval_service, name, getattr(storage, name))
    monkeypatch.setattr(retrieval_service, "embed_query", lambda _: FIXTURE_VECTOR)
    for name in ("start_retrieval_run", "complete_retrieval_run", "fail_retrieval_run"):
        monkeypatch.setattr(retrieval_service, name, lambda *_, **__: None)
    result = retrieval_service.retrieve_project_chunks(project, RetrieveRequest(
        query="fixture evidence", purpose="evidence_search", retrieval_mode=RetrievalMode.HOOK_FOCUSED,
    ))
    assert result.diagnostics.vector_index_status == "ready"
    assert result.diagnostics.vector_matches and result.results
    assert {hit.chunk_id for hit in result.results} <= {row["chunk_id"] for row in published}

    assert indexing_tasks.index_project_task.run(job.id) == {"status": "PARTIAL_READY"}
    entitlement = db_session.get(UserEntitlement, principal.user_id)
    assert (entitlement.reserved, entitlement.consumed) == (0, 1)
    assert not db_session.scalars(select(ProviderOperation)).all()
    assert len(db_session.scalars(select(UsageEvent).where(
        UsageEvent.kind == "analysis_completed", UsageEvent.reference_id == reservation.id,
    )).all()) == 1


def test_fastembed_384_rest_roundtrip(rest_collection):
    compatibility = contract.IndexCompatibility.current()
    assert compatibility.model == "BAAI/bge-small-en-v1.5" and compatibility.dimension == DIMENSION
    print(f"FastEmbed {version('fastembed')}, tokenizers {version('tokenizers')}, space {compatibility.version}")
    chunks = _manifest(2, compatibility)
    embeddings = embedding_service.embed_texts([chunk.text for chunk in chunks])
    update = vectors.upsert_chunk_vectors(chunks, embeddings)
    accepted, stats = _verify(chunks, compatibility, update=update)
    assert set(accepted) == {chunk.qdrant_point_id for chunk in chunks}, stats.summary()

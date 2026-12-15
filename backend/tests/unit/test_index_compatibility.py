from copy import deepcopy
from dataclasses import replace

import pytest
from qdrant_client.models import Distance, PointStruct, VectorParams

from app.core.config import get_settings
from app.models.rag import RetrieveRequest
from app.rag import index_compatibility as contract, indexing_service, retrieval_service
from app.schemas.retrieval import RetrievalMode
from app.services import qdrant_service


def _index(state):
    return indexing_service.index_project(state.project_id)


def _status(state):
    return retrieval_service.list_project_chunks(state.project_id).vector_index_status


def _retrieve(state, purpose):
    return retrieval_service.retrieve_project_chunks(state.project_id, RetrieveRequest(
        query="guide planning captions", purpose=purpose, retrieval_mode=RetrievalMode.HOOK_FOCUSED,
    ))


@pytest.mark.parametrize("change", ["model", "version", "preprocessing", "chunking", "legacy"])
def test_incompatible_index_requires_rebuild(offline_vector_index, change, monkeypatch):
    state = offline_vector_index
    assert _index(state).status == "indexed"
    assert _status(state) == "ready"
    initial = len(state.embeddings)
    if change == "model":
        state.compatibility = replace(state.compatibility, model="another-model")
    elif change == "legacy":
        for row in state.sql:
            row["embedding_model_version"] = None
    else:
        state.compatibility = replace(state.compatibility, version=f"index-v1:{change}")
    assert _status(state) == "reindex_required"
    assert not _retrieve(state, "evidence_search").results

    # Legacy SQL cannot authorize reuse, even if a fully verified current
    # generation from a prior attempt still exists in Qdrant.
    if change == "legacy":
        state.client.delete_collection(get_settings().qdrant_collection)
    assert _index(state).status == "indexed"
    assert len(state.embeddings) == initial * 2
    assert _status(state) == "ready"


def test_chunking_and_tokenizer_change_the_derived_policy(monkeypatch):
    from app.services.embedding_service import EmbeddingSpace

    space = EmbeddingSpace("fixture-model", 384, "original-tokenizer-space")
    monkeypatch.setattr(contract, "get_embedding_space", lambda: space)
    standard = contract.IndexCompatibility.current()
    with monkeypatch.context() as patch:
        patch.setattr(contract, "CHUNKING_POLICY", "new-boundaries")
        assert contract.IndexCompatibility.current() != standard
    monkeypatch.setattr(contract, "get_embedding_space", lambda: replace(space, version="changed-tokenizer-space"))
    changed = contract.IndexCompatibility.current()
    assert changed.version != standard.version
    assert changed.model == standard.model and changed.dimension == standard.dimension


def test_source_changes_and_text_change_prevent_stale_reuse(offline_vector_index):
    state = offline_vector_index
    assert _index(state).status == "indexed"
    original_ids = {row["qdrant_point_id"] for row in state.sql}
    state.chunks[0].text = "Recorded views: 400"
    state.snapshot = replace(state.snapshot, fingerprint="changed-metadata")
    assert _status(state) == "reindex_required"
    assert _index(state).status == "indexed"
    assert state.embeddings.count(state.chunks[1].text) == 1
    assert state.embeddings[-1] == state.chunks[0].text
    assert not original_ids.intersection(row["qdrant_point_id"] for row in state.sql)
    revised = "revision-2"
    for chunk in state.chunks:
        chunk.evidence_revision = revised
    state.snapshot = replace(state.snapshot, fingerprint=revised, revisions={
        ("fixture-content", "content_1", "youtube"): revised,
    })
    assert _status(state) == "reindex_required"
    assert not _retrieve(state, "assistant").results
    assert _index(state).status == "indexed"
    assert state.embeddings.count(state.chunks[1].text) == 2


def test_collection_distance_and_named_vector_are_rejected(offline_vector_index):
    state = offline_vector_index
    name = get_settings().qdrant_collection
    for vectors in (VectorParams(size=2, distance=Distance.DOT),
                    {"named": VectorParams(size=2, distance=Distance.COSINE)}):
        state.client.create_collection(name, vectors_config=vectors)
        response = _index(state)
        assert response.status == "failed"
        assert "unnamed" in response.message and not state.publications
        state.client.delete_collection(name)


def test_partial_upsert_stays_unpublished_and_retry_reuses_verified_points(offline_vector_index, monkeypatch, caplog):
    state = offline_vector_index
    original = indexing_service.upsert_chunk_vectors
    with monkeypatch.context() as patch:
        patch.setattr(indexing_service, "upsert_chunk_vectors", lambda chunks, vectors: original(chunks[:1], vectors[:1]))
        assert _index(state).status == "failed"
        assert state.sql == [] and _status(state) == "pending"
        diagnostic = next(entry for entry in caplog.records if entry.msg == "indexing.failed")
        assert diagnostic.failure.code == "INDEX_VERIFICATION_FAILED"
        assert diagnostic.failure.stage == "vector_readback"
    assert _index(state).status == "indexed"
    assert state.embeddings == [chunk.text for chunk in state.chunks] + [state.chunks[1].text]
    assert _status(state) == "ready"
    assert len(state.publications) == 1
    state.sql.pop()
    assert _status(state) == "reindex_required"


def test_source_change_before_publication_cannot_publish(offline_vector_index, monkeypatch):
    state = offline_vector_index
    original = indexing_service.upsert_chunk_vectors
    def changed(chunks, vectors):
        ids = original(chunks, vectors)
        state.snapshot = replace(state.snapshot, fingerprint="concurrent edit")
        return ids
    with monkeypatch.context() as patch:
        patch.setattr(indexing_service, "upsert_chunk_vectors", changed)
        assert _index(state).status == "failed"
        assert state.sql == []
    assert _index(state).status == "indexed"


def test_current_retrieval_excludes_legacy_foreign_and_stale_hits(offline_vector_index):
    state = offline_vector_index
    assert _index(state).status == "indexed"
    name = get_settings().qdrant_collection
    source = state.sql[1].copy()
    source.pop("qdrant_point_id")
    for n, changes in enumerate([
        {"embedding_model_name": "incompatible-same-dimension"},
        {"embedding_model_version": None},
        {"evidence_revision": "stale"},
        {"project_id": "a-different-project"},
        {"content_id": "a-different-content"},
    ]):
        state.client.upsert(name, [PointStruct(id=n, vector=[0.6, 0.8], payload={**source, **changes})])
    valid = _retrieve(state, "evidence_search")
    assert valid.diagnostics.vector_matches == 2
    assert {row.chunk_id for row in valid.results} == {row["chunk_id"] for row in state.sql}


@pytest.mark.parametrize("purpose", ["assistant", "evidence_search"])
def test_forged_current_point_cannot_attach_a_similarity_score(offline_vector_index, monkeypatch, purpose):
    state = offline_vector_index
    assert _index(state).status == "indexed"
    row = deepcopy(state.sql[1])
    point_id = row.pop("qdrant_point_id")
    row["text"] = "Unrelated text under a current point ID"
    monkeypatch.setattr(retrieval_service, "search_project_chunks", lambda **_: [
        {"point_id": point_id, "payload": row, "score": 1.0}
    ])
    observed = []
    rank = retrieval_service.rerank_candidates
    def record(candidates, **kwargs):
        observed.extend(candidates)
        return rank(candidates, **kwargs)
    monkeypatch.setattr(retrieval_service, "rerank_candidates", record)

    result = _retrieve(state, purpose)
    if purpose == "evidence_search":
        assert result.results == [] and result.diagnostics.vector_matches == 0
    else:
        assert observed and all(candidate.semantic_score == 0 for candidate in observed)
        assert all(candidate.text != row["text"] for candidate in observed)


def test_source_snapshot_ignores_public_metric_refresh_timestamps(monkeypatch):
    item = {"id": "video", "slot": "content_1", "platform": "youtube", "views": 10,
            "transcript_evidence": {"revision": "source-revision", "policy_version": contract.EVIDENCE_POLICY_VERSION}}
    metrics = [{"source_method": "public_extractor", "views": 10, "updated_at": "first"}]
    monkeypatch.setattr(contract, "list_video_records", lambda _: [item])
    monkeypatch.setattr(contract, "list_metric_source_records", lambda _: metrics)
    first = contract.read_source_snapshot("fixture")
    metrics[0]["updated_at"] = "second"
    assert contract.read_source_snapshot("fixture") == first
    item["views"] = 20
    assert contract.read_source_snapshot("fixture") != first


def test_missing_remote_point_downgrades_existing_publication(offline_vector_index):
    state = offline_vector_index
    assert _index(state).status == "indexed"
    state.client.delete(
        get_settings().qdrant_collection,
        points_selector=[state.sql[0]["qdrant_point_id"]],
    )
    assert _status(state) == "reindex_required"
    assert not _retrieve(state, "evidence_search").results


def test_wrong_remote_payload_under_current_id_blocks_readiness(offline_vector_index):
    state = offline_vector_index
    assert _index(state).status == "indexed"
    state.client.set_payload(
        get_settings().qdrant_collection, {"text": "different evidence"},
        points=[state.sql[0]["qdrant_point_id"]],
    )
    assert _status(state) == "reindex_required"
    assert not _retrieve(state, "evidence_search").results
    assert _index(state).status == "indexed"
    assert _status(state) == "ready"



@pytest.mark.parametrize(("boundary", "code", "stage"), [
    ("upsert_chunk_vectors", "INDEX_UPSERT_FAILED", "vector_upsert"),
    ("publish_rag_index", "INDEX_PUBLICATION_FAILED", "sql_publication"),
])
def test_index_failure_events_do_not_change_failure_or_publish(
        offline_vector_index, monkeypatch, caplog, boundary, code, stage):
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic private dependency details")
    monkeypatch.setattr(indexing_service, boundary, fail)
    response = _index(offline_vector_index)
    assert response.status == "failed"
    assert not offline_vector_index.publications
    event = next(entry for entry in caplog.records if entry.msg == "indexing.failed")
    assert event.failure.code == code and event.failure.stage == stage
    assert event.diagnostic_exceptions[0]["exception_type"] == "RuntimeError"
    assert "synthetic private dependency details" not in caplog.text

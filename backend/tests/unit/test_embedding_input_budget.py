from types import SimpleNamespace

import pytest

from app.rag import indexing_service, retrieval_service
from app.schemas.retrieval import RetrievalMode
from app.services import embedding_service as service


@pytest.fixture
def embedding_stub(monkeypatch):
    calls = []
    class CharacterTokenizer:
        def encode(self, text, *, add_special_tokens):
            return SimpleNamespace(ids=range(len(text) + (2 if add_special_tokens else 0)))
    budget = service.EmbeddingTokenBudget(CharacterTokenizer(), 8)
    model = SimpleNamespace()
    runtime = service._EmbeddingRuntime("fixture", model, budget, 2, inference_ready=True)

    def embed(texts, *, batch_size):
        calls.append((texts, batch_size))
        return iter([[float(len(text)), float(i)] for i, text in enumerate(texts)])

    model.embed = embed
    monkeypatch.setattr(service, "_get_runtime", lambda: runtime)
    return runtime, calls


def test_exact_limit_special_tokens_and_batch_order(embedding_stub):
    runtime, calls = embedding_stub
    assert runtime.budget.count("  ABCDEF  ") == 8
    assert service.embed_texts(["  ABCDEF ", "短?!", "x"]) == [[6, 0], [3, 1], [1, 2]]
    assert calls == [(["ABCDEF", "短?!", "x"], service.EMBEDDING_BATCH_SIZE)]
    assert service.embed_query("ABCDEF") == [6, 0]


@pytest.mark.parametrize("texts", [[], [" "], ["short", "TOOLONG"], ["short", None]])
def test_input_guard_rejects_entire_batch_before_inference(embedding_stub, texts):
    _, calls = embedding_stub
    with pytest.raises(service.EmbeddingInputError):
        service.embed_texts(texts)
    assert calls == []


@pytest.mark.parametrize("vectors", [[[1, 2]], [[1, 2], [3, 4], [5, 6]], [[1, 2], [3]], [[1, 2], [3, float("nan")]]])
def test_invalid_vectors_cannot_return_partial_or_misaligned_batch(embedding_stub, vectors):
    runtime, _ = embedding_stub
    runtime.model.embed = lambda *args, **kwargs: iter(vectors)
    with pytest.raises(service.EmbeddingOutputError):
        service.embed_texts(["one", "two"])


def test_retrieval_reports_oversized_query_without_search(monkeypatch, embedding_stub):
    _, calls = embedding_stub
    monkeypatch.setattr(retrieval_service, "search_project_chunks",
                        lambda **_: pytest.fail("would search using an invalid embedding"))
    with pytest.raises(retrieval_service.RetrievalValidationError, match="Shorten the question"):
        retrieval_service._semantic_results(project_id="fixture", query="abcdefg", top_k=3,
            mode=RetrievalMode.TRANSCRIPT_DEEP, platform=None, slot=None, source_type=None)
    assert not calls


def test_legacy_vector_hit_fails_controlled_when_its_source_exceeds_limit(monkeypatch, embedding_stub):
    _, calls = embedding_stub
    record = dict(chunk_id="chunk", project_id="project", platform="youtube", source_type="metadata",
                  chunk_index=0, text="abcdefg", content_hash="fixture", citation_label="Metadata")
    monkeypatch.setattr(indexing_service, "get_project_record", lambda *_: {"id": "project"})
    monkeypatch.setattr(indexing_service, "get_rag_chunks", lambda **_: [record])
    for name in ("is_qdrant_configured", "_has_reusable_embeddings", "_stored_points_exist"):
        monkeypatch.setattr(indexing_service, name, lambda *_: True)
    monkeypatch.setattr(indexing_service, "upsert_chunk_vectors",
                        lambda **_: pytest.fail("would write an invalid vector"))
    result = indexing_service.index_project("project", rebuild_chunks=False)
    assert result.status == "failed" and "Rebuild evidence chunks" in result.message
    assert not calls

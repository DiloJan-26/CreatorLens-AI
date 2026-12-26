import logging

from app.core.config import get_settings
from app.core.failures import Failure, OperationFailure
from app.core.indexing_failures import IndexingFailure, classify_index_failure
from app.core.logging import report_failure
from app.models.rag import IndexProjectResponse, OwnedIndexChunk, RagChunk
from app.rag.chunk_builder import build_project_chunks
from app.rag.index_compatibility import (
    ChunkRecord, IndexCompatibility, manifest_point_ids, point_payload,
    read_source_snapshot,
)
from app.services.embedding_service import EmbeddingInputError, embed_texts, validate_embedding_inputs
from app.services.execution_authority import ExecutionRejected, checkpoint, current_execution
from app.services.hash_service import hash_chunk
from app.services.qdrant_service import (
    QdrantCollectionError, QdrantConfigurationError, ReadbackDiagnostics, ensure_qdrant_collection,
    is_qdrant_configured, read_compatible_vectors, upsert_chunk_vectors, valid_vector,
)
from app.services.storage_compat_service import (
    get_project_record, get_rag_chunks, publish_rag_index, update_project_embedding_observation,
)


class ProjectIndexingNotFoundError(Exception):
    """Raised when a project cannot be found for indexing."""


logger = logging.getLogger(__name__)


def index_project(project_id: str, *, raise_on_failure: bool = False) -> IndexProjectResponse:
    """Keep the HTTP response contract while preserving typed worker failures."""
    try:
        return _index_project(project_id)
    except IndexingFailure as exc:
        if raise_on_failure:
            raise
        return _failed_response(project_id, exc.chunks, exc.failure.public_message)


def _index_project(project_id: str) -> IndexProjectResponse:
    """Build one project's index using persisted evidence and no provider extraction."""
    if get_project_record(project_id) is None:
        raise ProjectIndexingNotFoundError("Project not found.")
    if not is_qdrant_configured():
        _fail_index(project_id, [], "VECTOR_STORE_UNCONFIGURED", "collection_validation", "Qdrant is not configured.")

    chunks: list[RagChunk] = []
    readback = None
    stage = "source_snapshot"
    try:
        from app.db.repositories.storage_repository import verify_index_extraction
        verify_index_extraction(project_id)
        previous = get_rag_chunks(project_id)
        source_snapshot = read_source_snapshot(project_id)
        stage = "embedding_compatibility"
        compatibility = IndexCompatibility.current()
        stage = "chunk_construction"
        drafts = build_project_chunks(project_id)
        if not drafts:
            _fail_index(project_id, [], "INDEX_EVIDENCE_MISSING", stage, "No extracted content data found to index.")
        texts = [chunk.text for chunk in drafts]
        stage = "embedding_input"
        validate_embedding_inputs(texts)

        for chunk in drafts:
            if not source_snapshot.owns(chunk.model_dump(), project_id):
                _fail_index(project_id, drafts, "INDEX_SOURCE_INVALID", stage, "Source evidence changed or could not be verified.")
            text_hash = hash_chunk(chunk.text)
            chunks.append(chunk.model_copy(update={
                "qdrant_point_id": None,
                "chunk_hash": text_hash,
                "embedding_hash": compatibility.embedding_hash(text_hash, chunk.evidence_revision),
                "embedding_model_name": compatibility.model,
                "embedding_model_version": compatibility.version,
            }))

        execution = current_execution.get()
        if execution is not None:
            chunks = [OwnedIndexChunk(**chunk.model_dump(), publication_id=execution.publication_id) for chunk in chunks]
        point_ids = manifest_point_ids([point_payload(chunk) for chunk in chunks], source_snapshot)
        for chunk in chunks:
            chunk.qdrant_point_id = point_ids[chunk.chunk_id]
        if len(point_ids) != len(chunks):
            _fail_index(project_id, chunks, "INDEX_IDENTITIES_INVALID", stage, "Evidence chunks contain duplicate identities.")
        records = [chunk.model_dump() for chunk in chunks]

        stage = "collection_validation"
        ensure_qdrant_collection(compatibility.dimension)
        # Current-generation points may already exist after a crash before SQL publication.
        stage = "vector_readback"
        readback = ReadbackDiagnostics("current_generation", len(records), compatibility.dimension)
        verified = read_compatible_vectors(records, compatibility, diagnostics=readback)
        reused_all = len(verified) == len(records)
        if not reused_all:
            missing = [chunk for chunk in chunks if chunk.qdrant_point_id not in verified]
            stage = "cached_vector_readback"
            cached = _cached_vectors(project_id, previous, compatibility)
            to_embed = [chunk for chunk in missing if _cache_key(chunk.model_dump()) not in cached]
            stage = "embedding_inference"
            if to_embed:
                checkpoint(project_id, stage, "index")
            generated = embed_texts([chunk.text for chunk in to_embed]) if to_embed else []
            if len(generated) != len(to_embed) or not all(valid_vector(v, compatibility.dimension) for v in generated):
                _fail_index(project_id, chunks, "EMBEDDING_OUTPUT_INVALID", stage, "Embedding service returned no usable vectors.")
            generated_by_id = dict(zip((chunk.chunk_id for chunk in to_embed), generated, strict=True))
            vectors = [
                generated_by_id[chunk.chunk_id] if chunk.chunk_id in generated_by_id
                else cached[_cache_key(chunk.model_dump())]
                for chunk in missing
            ]
            stage = "vector_upsert"
            checkpoint(project_id, stage, "index")
            update = upsert_chunk_vectors(missing, vectors)
            stage = "vector_readback"
            readback = ReadbackDiagnostics(
                "after_upsert", len(missing), compatibility.dimension,
                upsert_status=update.status.value if update is not None else None,
            )
            verified.update(read_compatible_vectors(
                [chunk.model_dump() for chunk in missing], compatibility, diagnostics=readback,
            ))
            if len(verified) != len(records):
                _fail_index(project_id, chunks, "INDEX_VERIFICATION_FAILED", stage,
                            "Vector write was incomplete or incompatible. Retry indexing.", retryable=True,
                            readback=readback)
            reused_all = not to_embed

        stage = "source_freshness"
        if read_source_snapshot(project_id) != source_snapshot:
            _fail_index(project_id, chunks, "INDEX_SOURCE_CHANGED", stage,
                        "Source evidence changed during indexing. Retry indexing.", retryable=True)
        stage = "sql_publication"
        published = previous != records and publish_rag_index(project_id, chunks, previous)
        if not published:
            # An identical concurrent rebuild (or a cache hit) can already be current.
            if {row["chunk_id"]: row for row in get_rag_chunks(project_id)} != {
                row["chunk_id"]: row for row in records
            }:
                _fail_index(project_id, chunks, "INDEX_PUBLICATION_CONFLICT", stage,
                            "The index changed during publication. Retry indexing.", retryable=True)
        if read_source_snapshot(project_id) != source_snapshot:
            _fail_index(project_id, chunks, "INDEX_SOURCE_CHANGED", "post_publication_freshness",
                        "Source evidence changed during publication. Retry indexing.", retryable=True)

    except (ExecutionRejected, OperationFailure):
        raise
    except (EmbeddingInputError, QdrantCollectionError, QdrantConfigurationError) as exc:
        code = ("EMBEDDING_INPUT_INVALID" if isinstance(exc, EmbeddingInputError)
                else "INDEX_INCOMPATIBLE" if isinstance(exc, QdrantCollectionError)
                else "VECTOR_STORE_UNAVAILABLE")
        # These application-owned exceptions contain controlled configuration or
        # token-budget diagnostics. Preserve their existing public error contract.
        _fail_index(project_id, chunks, code, stage, str(exc), exc=exc,
                    readback=readback if stage == "vector_readback" else None)
    except Exception as exc:
        code = {"collection_validation": "VECTOR_STORE_UNAVAILABLE",
                "vector_readback": "INDEX_VERIFICATION_FAILED",
                "vector_upsert": "INDEX_UPSERT_FAILED",
                "sql_publication": "INDEX_PUBLICATION_FAILED"}.get(stage, "INDEXING_FAILED")
        _fail_index(project_id, chunks, code, stage, "Could not build or verify the evidence index.", exc=exc,
                    readback=readback if stage == "vector_readback" else None)

    # Leave unreferenced generations untouched so failed or concurrent builds cannot
    # delete a valid publication. Retrieval filters to the exact verified manifest.
    _record_embedding_observation(project_id, reused=reused_all)
    return _indexed_response(
        project_id=project_id, chunks=chunks,
        message="Compatible embedding vectors reused." if reused_all else "Project evidence indexed and verified.",
    )


def _fail_index(project_id, chunks, code, stage, message, *, retryable=False, exc=None, readback=None):
    failure = (classify_index_failure(exc, stage, code, message=message) if exc is not None
               else Failure(code, "indexing", stage, message, retryable=retryable))
    execution = current_execution.get()
    fields = {"project_id": project_id}
    if readback is not None:
        fields["vector_readback"] = {
            **readback.summary(),
            "manifest_records": len(chunks),
            "manifest_accepted_points": len(chunks) - readback.expected_records + readback.accepted_points,
        }
        if execution is not None:
            fields.update(job_id=execution.job_id, reservation_id=execution.reservation_id,
                          execution_generation=execution.generation, publication_id=execution.publication_id)
    report_failure(logger, "indexing.failed", failure, exc, level=logging.WARNING, **fields)
    raise IndexingFailure(failure, chunks) from exc


def _cache_key(record: ChunkRecord) -> tuple[object, ...]:
    return tuple(record.get(key) for key in (
        "content_id", "slot", "platform", "source_type", "evidence_revision", "embedding_hash",
    ))


def _cached_vectors(
    project_id: str, previous: list[ChunkRecord], compatibility: IndexCompatibility,
) -> dict[tuple[object, ...], list[float]]:
    owned = [row for row in previous if row.get("project_id") == project_id and row.get("content_id")]
    vectors = read_compatible_vectors(owned, compatibility)
    return {
        _cache_key(row): vectors[row["qdrant_point_id"]]
        for row in owned if row.get("qdrant_point_id") in vectors
    }


def _indexed_response(
    *, project_id: str, chunks: list[RagChunk], message: str
) -> IndexProjectResponse:
    settings = get_settings()
    return IndexProjectResponse(
        project_id=project_id,
        status="indexed",
        embedding_model=settings.embedding_model_name,
        qdrant_collection=settings.qdrant_collection,
        total_chunks=len(chunks),
        youtube_chunks=_platform_count(chunks, "youtube"),
        instagram_chunks=_platform_count(chunks, "instagram"),
        facebook_chunks=_platform_count(chunks, "facebook"),
        chunks_by_platform=_counts_by_field(chunks, "platform"),
        chunks_by_slot=_counts_by_field(chunks, "slot"),
        chunks_by_source_type=_counts_by_field(chunks, "source_type"),
        content_chunk_counts=_content_chunk_counts(chunks),
        message=message,
    )


def _record_embedding_observation(project_id: str, *, reused: bool) -> None:
    try:
        update_project_embedding_observation(
            project_id,
            embedding_reused=reused,
        )
    except ExecutionRejected:
        raise
    except Exception:
        logger.warning(
            "Could not persist embedding cache observation project_id=%s",
            project_id,
            exc_info=True,
        )


def _failed_response(
    project_id: str,
    chunks: list[RagChunk],
    message: str,
) -> IndexProjectResponse:
    settings = get_settings()

    return IndexProjectResponse(
        project_id=project_id,
        status="failed",
        embedding_model=settings.embedding_model_name,
        qdrant_collection=settings.qdrant_collection,
        total_chunks=len(chunks),
        youtube_chunks=_platform_count(chunks, "youtube"),
        instagram_chunks=_platform_count(chunks, "instagram"),
        facebook_chunks=_platform_count(chunks, "facebook"),
        chunks_by_platform=_counts_by_field(chunks, "platform"),
        chunks_by_slot=_counts_by_field(chunks, "slot"),
        chunks_by_source_type=_counts_by_field(chunks, "source_type"),
        content_chunk_counts=_content_chunk_counts(chunks),
        message=message,
    )


def _platform_count(chunks: list[RagChunk], platform: str) -> int:
    return sum(1 for chunk in chunks if chunk.platform == platform)


def _counts_by_field(chunks: list[RagChunk], field_name: str) -> dict[str, int]:
    counts: dict[str, int] = {}

    for chunk in chunks:
        value = getattr(chunk, field_name, None)

        if value is None:
            continue

        key = str(value)
        counts[key] = counts.get(key, 0) + 1

    return dict(sorted(counts.items()))


def _content_chunk_counts(chunks: list[RagChunk]) -> list[dict[str, object]]:
    counts: dict[tuple[str, str], int] = {}

    for chunk in chunks:
        slot = str(chunk.slot or "content")
        platform = str(chunk.platform)
        key = (slot, platform)
        counts[key] = counts.get(key, 0) + 1

    return [
        {
            "slot": slot,
            "label": _slot_label(slot),
            "platform": platform,
            "chunks": count,
        }
        for (slot, platform), count in sorted(
            counts.items(),
            key=lambda item: (_slot_sort_key(item[0][0]), item[0][1]),
        )
    ]


def _slot_label(slot: str) -> str:
    if slot == "content_1":
        return "Content 1"

    if slot == "content_2":
        return "Content 2"

    return "Content"


def _slot_sort_key(slot: str) -> int:
    if slot == "content_1":
        return 0

    if slot == "content_2":
        return 1

    return 2

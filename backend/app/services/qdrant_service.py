import math
from typing import Any

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    HasIdCondition,
    FieldCondition,
    Filter,
    FilterSelector,
    MatchValue,
    PayloadSchemaType,
    PointStruct,
    VectorParams,
)

from app.core.config import get_settings, setting_value
from app.models.rag import RagChunk
from app.rag.index_compatibility import IndexCompatibility, matches_point, point_payload


class QdrantConfigurationError(Exception):
    """Raised when Qdrant is not configured for vector storage."""


class QdrantCollectionError(Exception):
    """Raised when the configured Qdrant collection is incompatible."""


FILTER_PAYLOAD_FIELDS = (
    "project_id", "slot", "platform", "source_type",
    "embedding_model_name", "embedding_model_version",
)


def get_qdrant_client() -> QdrantClient:
    settings = get_settings()
    qdrant_url = (settings.qdrant_url or "").strip()

    if not qdrant_url:
        raise QdrantConfigurationError("QDRANT_URL is missing.")

    return QdrantClient(
        url=qdrant_url,
        api_key=(settings.qdrant_api_key or None),
        timeout=setting_value(settings,'qdrant_timeout_seconds'),
    )


def is_qdrant_configured() -> bool:
    return bool((get_settings().qdrant_url or "").strip())


def list_qdrant_collections() -> list[str]:
    client = get_qdrant_client()
    collections_response = client.get_collections()

    return [collection.name for collection in collections_response.collections]


def ensure_qdrant_collection(vector_size: int) -> None:
    if vector_size <= 0:
        raise QdrantCollectionError("Vector size must be greater than zero.")

    settings = get_settings()
    collection_name = settings.qdrant_collection
    client = get_qdrant_client()
    existing_collections = list_qdrant_collections()

    if collection_name not in existing_collections:
        client.create_collection(
            collection_name=collection_name,
            vectors_config=VectorParams(
                size=vector_size,
                distance=Distance.COSINE,
            ),
        )
        ensure_qdrant_payload_indexes()
        return

    _require_dense_cosine(client, collection_name, vector_size)
    ensure_qdrant_payload_indexes()


def ensure_qdrant_payload_indexes() -> None:
    settings = get_settings()
    collection_name = settings.qdrant_collection
    client = get_qdrant_client()

    if collection_name not in list_qdrant_collections():
        return

    existing_indexes = _collection_payload_indexes(client, collection_name)

    for field_name in FILTER_PAYLOAD_FIELDS:
        if field_name in existing_indexes:
            continue

        client.create_payload_index(
            collection_name=collection_name,
            field_name=field_name,
            field_schema=PayloadSchemaType.KEYWORD,
            wait=True,
        )


def delete_project_points(project_id: str, keep_point_ids: list[str] | None = None) -> None:
    settings = get_settings()
    collection_name = settings.qdrant_collection

    if collection_name not in list_qdrant_collections():
        return

    ensure_qdrant_payload_indexes()

    client = get_qdrant_client()
    client.delete(
        collection_name=collection_name,
        points_selector=FilterSelector(
            filter=Filter(
                must_not=[HasIdCondition(has_id=keep_point_ids)] if keep_point_ids else None,
                must=[
                    FieldCondition(
                        key="project_id",
                        match=MatchValue(value=project_id),
                    )
                ]
            )
        ),
        wait=True,
    )


def upsert_chunk_vectors(
    chunks: list[RagChunk],
    vectors: list[list[float]],
) -> list[str]:
    if len(chunks) != len(vectors):
        raise ValueError("Chunk and vector counts must match.")

    settings = get_settings()
    collection_name = settings.qdrant_collection
    client = get_qdrant_client()
    point_ids = [chunk.qdrant_point_id for chunk in chunks]
    if not all(point_ids) or len(set(point_ids)) != len(chunks):
        raise ValueError("Index publication requires distinct precomputed point IDs.")

    points = [
        PointStruct(
            id=point_id,
            vector=vector,
            payload=point_payload(chunk),
        )
        for chunk, vector, point_id in zip(chunks, vectors, point_ids, strict=True)
    ]

    if points:
        client.upsert(
            collection_name=collection_name,
            points=points,
            wait=True,
        )

    return [str(point_id) for point_id in point_ids]


def read_compatible_vectors(
    records: list[dict[str, Any]], compatibility: IndexCompatibility,
) -> dict[str, list[float]]:
    """Read back stored vectors only when their payload and SQL linkage agree."""
    if not records:
        return {}
    collection = get_settings().qdrant_collection
    client = get_qdrant_client()
    _require_dense_cosine(client, collection, compatibility.dimension)
    compatible_records = [row for row in records if compatibility.matches(row)]
    return {
        str(point.id): point.vector
        for point in _matching_points(client, collection, compatible_records, with_vectors=True)
        if valid_vector(point.vector, compatibility.dimension)
    }


def _matching_points(
    client: QdrantClient, collection: str, records: list[dict[str, Any]], *, with_vectors: bool,
):
    by_id = {row["qdrant_point_id"]: row for row in records if row.get("qdrant_point_id")}
    ids = list(by_id)
    for offset in range(0, len(ids), 32):
        points = client.retrieve(
            collection_name=collection, ids=ids[offset:offset + 32],
            with_payload=True, with_vectors=with_vectors,
        )
        for point in points:
            point_id = str(point.id)
            row = by_id.get(point_id)
            if row is not None and matches_point(row, point.payload, point_id):
                yield point


def valid_vector(vector: Any, dimension: int) -> bool:
    return isinstance(vector, list) and len(vector) == dimension and all(
        isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        for value in vector
    )


def index_points_present(
    records: list[dict[str, Any]], compatibility: IndexCompatibility,
) -> bool:
    # The caller has already verified the complete SQL manifest and its active policy.
    # Read payloads without fetching vectors, so a wrong payload cannot look ready
    # solely because it shares the expected point ID.
    collection = get_settings().qdrant_collection
    client = get_qdrant_client()
    if collection not in list_qdrant_collections():
        return False
    _require_dense_cosine(client, collection, compatibility.dimension)
    return len({point.id for point in _matching_points(
        client, collection, records, with_vectors=False,
    )}) == len(records)


def search_project_chunks(
    project_id: str,
    query_vector: list[float],
    top_k: int = 6,
    platform: str | None = None,
    slot: str | None = None,
    source_type: str | None = None,
    *,
    compatibility: IndexCompatibility,
    point_ids: list[str],
) -> list[dict[str, Any]]:
    settings = get_settings()
    collection_name = settings.qdrant_collection

    if not point_ids:
        return []
    if not valid_vector(query_vector, compatibility.dimension):
        raise QdrantCollectionError("Query vector does not match the active embedding dimensions.")
    client = get_qdrant_client()
    _require_dense_cosine(client, collection_name, compatibility.dimension)
    query_filter = _project_search_filter(
        project_id=project_id,
        platform=platform,
        slot=slot,
        source_type=source_type,
        compatibility=compatibility,
        point_ids=point_ids,
    )
    safe_limit = max(1, min(top_k, 50))

    if hasattr(client, "query_points"):
        response = client.query_points(
            collection_name=collection_name,
            query=query_vector,
            query_filter=query_filter,
            limit=safe_limit,
            with_payload=True,
            with_vectors=False,
        )
        points = getattr(response, "points", [])
    else:
        points = client.search(
            collection_name=collection_name,
            query_vector=query_vector,
            query_filter=query_filter,
            limit=safe_limit,
            with_payload=True,
            with_vectors=False,
        )

    return [_point_to_search_result(point) for point in points]


def _project_search_filter(
    project_id: str,
    platform: str | None = None,
    slot: str | None = None,
    source_type: str | None = None,
    *,
    compatibility: IndexCompatibility,
    point_ids: list[str],
) -> Filter:
    fields = {
        "project_id": project_id, "platform": platform, "slot": slot, "source_type": source_type,
        "embedding_model_name": compatibility.model, "embedding_model_version": compatibility.version,
    }
    conditions = [FieldCondition(key=key, match=MatchValue(value=value))
                  for key, value in fields.items() if value is not None]
    return Filter(must=[*conditions, HasIdCondition(has_id=point_ids)])


def _point_to_search_result(point: Any) -> dict[str, Any]:
    payload = getattr(point, "payload", None)
    score = getattr(point, "score", 0.0)

    return {
        "point_id": str(getattr(point, "id", "")),
        "payload": payload if isinstance(payload, dict) else {},
        "score": float(score) if isinstance(score, int | float) else 0.0,
    }


def _require_dense_cosine(client: QdrantClient, collection: str, dimension: int) -> None:
    info = client.get_collection(collection)
    vectors = _nested_attr(info, ["config", "params", "vectors"])
    if _nested_attr(vectors, ["size"]) != dimension or _nested_attr(vectors, ["distance"]) != Distance.COSINE:
        raise QdrantCollectionError(
            f"Qdrant collection requires one unnamed {dimension}-dimensional cosine vector."
        )


def _collection_payload_indexes(
    client: QdrantClient,
    collection_name: str,
) -> set[str]:
    collection_info = client.get_collection(collection_name)
    payload_schema = getattr(collection_info, "payload_schema", None)

    if isinstance(payload_schema, dict):
        return {str(key) for key in payload_schema}

    return set()


def _nested_attr(value: Any, keys: list[str]) -> Any:
    current = value

    for key in keys:
        if current is None:
            return None

        if isinstance(current, dict):
            current = current.get(key)
            continue

        current = getattr(current, key, None)

    return current

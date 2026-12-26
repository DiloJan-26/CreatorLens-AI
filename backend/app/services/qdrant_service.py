import math
from collections import Counter
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
from qdrant_client import QdrantClient
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from qdrant_client.models import (
    Distance,
    HasIdCondition,
    FieldCondition,
    Filter,
    FilterSelector,
    MatchValue,
    PayloadSchemaType,
    PointStruct,
    UpdateResult,
    VectorParams,
)

from app.core.config import get_settings, setting_value
from app.models.rag import OwnedIndexChunk, RagChunk
from app.rag.index_compatibility import IndexCompatibility, matches_payload_field, matches_point, point_payload


class QdrantConfigurationError(Exception):
    """Raised when Qdrant is not configured for vector storage."""


class QdrantCollectionError(Exception):
    """Raised when the configured Qdrant collection is incompatible."""


FILTER_PAYLOAD_FIELDS = (
    "project_id", "slot", "platform", "source_type",
    "embedding_model_name", "embedding_model_version",
)
READBACK_BATCH_SIZE = 32
READBACK_SAMPLE_LIMIT = 5
READBACK_FIELD_LIMIT = 6


@dataclass
class ReadbackDiagnostics:
    phase: str
    expected_records: int
    vector_dimension: int
    upsert_status: str | None = None
    compatible_records: int = 0
    requested_points: int = 0
    returned_points: int = 0
    accepted_points: int = 0
    batch: int = 0
    rejections: Counter[str] = field(default_factory=Counter)
    samples: list[dict[str, Any]] = field(default_factory=list)

    def reject(self, reason: str, point_id: str | None = None, *, fields=None) -> None:
        self.rejections[reason] += 1
        if (point_id is None or len(self.samples) >= READBACK_SAMPLE_LIMIT
                or any(sample["reason"] == reason for sample in self.samples)):
            return
        try:
            safe_id = str(UUID(point_id))
        except (ValueError, TypeError, AttributeError):
            return
        sample = {"reason": reason, "point_id": safe_id, "batch": self.batch}
        if fields:
            sample["fields"] = fields[:READBACK_FIELD_LIMIT]
        self.samples.append(sample)

    def summary(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "expected_records": self.expected_records,
            "compatible_records": self.compatible_records,
            "requested_points": self.requested_points,
            "returned_points": self.returned_points,
            "accepted_points": self.accepted_points,
            "missing_expected_ids": self.rejections["missing_expected_id"],
            "unexpected_ids": self.rejections["unexpected_id"],
            "upsert_status": self.upsert_status,
            "batch": self.batch,
            "vector_dimension": self.vector_dimension,
            "rejections": dict(self.rejections),
            "samples": self.samples,
        }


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
) -> UpdateResult | None:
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
        return client.upsert(
            collection_name=collection_name,
            points=points,
            wait=True,
        )

    return None


def read_compatible_vectors(
    records: list[dict[str, Any]], compatibility: IndexCompatibility,
    *, diagnostics: ReadbackDiagnostics | None = None,
) -> dict[str, list[float]]:
    """Read back stored vectors only when their payload and SQL linkage agree."""
    if not records:
        return {}
    verified = {}
    try:
        collection = get_settings().qdrant_collection
        client = get_qdrant_client()
        _require_dense_cosine(client, collection, compatibility.dimension, diagnostics=diagnostics)
        compatible_records = []
        for row in records:
            if compatibility.matches(row):
                compatible_records.append(row)
                if diagnostics is not None and not row.get("qdrant_point_id"):
                    diagnostics.reject("invalid_local_record")
            elif diagnostics is not None:
                diagnostics.reject("invalid_local_record", row.get("qdrant_point_id"))
        if diagnostics is not None:
            diagnostics.compatible_records = len(compatible_records)
        for point in _matching_points(
            client, collection, compatible_records, with_vectors=True, diagnostics=diagnostics,
        ):
            reason = _vector_rejection(point.vector, compatibility.dimension)
            if reason is None:
                verified[str(point.id)] = point.vector
            elif diagnostics is not None:
                diagnostics.reject(reason, str(point.id))
    except (ResponseHandlingException, UnexpectedResponse, httpx.HTTPError, OSError) as exc:
        if diagnostics is not None:
            cause = exc.source if isinstance(exc, ResponseHandlingException) else exc
            if isinstance(cause, (httpx.TransportError, OSError)):
                diagnostics.reject("readback_transport_failure")
            elif isinstance(exc, UnexpectedResponse):
                diagnostics.reject("readback_http_error")
            else:
                diagnostics.reject("readback_response_error")
        raise
    finally:
        if diagnostics is not None:
            diagnostics.accepted_points = len(verified)
    return verified


def _matching_points(
    client: QdrantClient, collection: str, records: list[dict[str, Any]], *, with_vectors: bool,
    diagnostics: ReadbackDiagnostics | None = None,
):
    by_id = {row["qdrant_point_id"]: row for row in records if row.get("qdrant_point_id")}
    ids = list(by_id)
    for batch, offset in enumerate(range(0, len(ids), READBACK_BATCH_SIZE), start=1):
        requested = ids[offset:offset + READBACK_BATCH_SIZE]
        if diagnostics is not None:
            diagnostics.batch = batch
            diagnostics.requested_points += len(requested)
        points = client.retrieve(
            collection_name=collection, ids=requested,
            with_payload=True, with_vectors=with_vectors,
        )
        if diagnostics is not None:
            returned = {str(point.id) for point in points}
            diagnostics.returned_points += len(points)
            for point_id in requested:
                if point_id not in returned:
                    diagnostics.reject("missing_expected_id", point_id)
            for point_id in sorted(returned.difference(requested)):
                diagnostics.reject("unexpected_id", point_id)
        for point in points:
            point_id = str(point.id)
            row = by_id.get(point_id)
            if row is not None and matches_point(row, point.payload, point_id):
                yield point
            elif row is not None and diagnostics is not None:
                _describe_payload_rejection(diagnostics, row, point.payload, point_id)


def _describe_payload_rejection(diagnostics, record, payload, point_id):
    if not isinstance(payload, dict):
        diagnostics.reject("invalid_payload_type", point_id)
        return
    missing, mismatched = [], []
    for name in OwnedIndexChunk.model_fields:
        if name not in record or name == "qdrant_point_id":
            continue
        expected = record[name]
        if name not in payload:
            missing.append({"field": name, "expected_type": type(expected).__name__, "returned_type": "missing"})
        elif not matches_payload_field(name, expected, payload[name]):
            mismatched.append({"field": name, "expected_type": type(expected).__name__,
                               "returned_type": type(payload[name]).__name__})
    if missing:
        diagnostics.reject("missing_payload_fields", point_id, fields=missing)
    if mismatched:
        diagnostics.reject("mismatched_payload_values", point_id, fields=mismatched)


def valid_vector(vector: Any, dimension: int) -> bool:
    return _vector_rejection(vector, dimension) is None


def _vector_rejection(vector: Any, dimension: int) -> str | None:
    if isinstance(vector, dict):
        return "unexpected_named_vector"
    if not isinstance(vector, list) or len(vector) != dimension:
        return "wrong_vector_shape"
    for value in vector:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return "invalid_vector_element"
        if not math.isfinite(value):
            return "non_finite_vector"
    return None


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


def _require_dense_cosine(
    client: QdrantClient, collection: str, dimension: int, *, diagnostics: ReadbackDiagnostics | None = None,
) -> None:
    info = client.get_collection(collection)
    vectors = _nested_attr(info, ["config", "params", "vectors"])
    if _nested_attr(vectors, ["size"]) != dimension or _nested_attr(vectors, ["distance"]) != Distance.COSINE:
        if diagnostics is not None:
            diagnostics.reject("unexpected_named_vector_configuration" if isinstance(vectors, dict)
                               else "incompatible_collection_vector")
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

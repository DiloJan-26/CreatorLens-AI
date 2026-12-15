import logging
import math
import re
from time import perf_counter
from typing import Any

from qdrant_client.http.exceptions import ApiException

from app.models.rag import (
    RagChunk,
    RagChunkListResponse,
    RetrieveRequest,
    RetrievedChunk,
    RetrievalDiagnostics,
    RetrievalMatchDetails,
    VectorIndexStatus,
    RetrieveResponse,
)
from app.rag.evidence_validation import ANALYTICAL_SOURCES, VERBAL_SOURCES, SourceEvidence, valid_timing
from app.rag.index_compatibility import (
    IndexCompatibility, SourceSnapshot, matches_point, published_point_ids, read_source_snapshot,
)
from app.rag.hybrid_search import (
    HybridCandidate, build_hybrid_candidates, eligible_candidates, matching_query_terms,
)
from app.rag.query_router import classify_question, get_retrieval_plan, parse_target_reference_slots
from app.rag.reranker import (
    COMPARISON_SLOTS, KEYWORD_WEIGHT, RANKING_POLICY_VERSION, SEMANTIC_WEIGHT,
    SOURCE_TYPE_WEIGHT, RankedCandidate, rerank_candidates,
)
from app.core.config import get_settings
from app.core.failures import Failure, classify_failure
from app.core.logging import report_failure
from app.services.hash_service import hash_payload
from app.schemas.retrieval import (
    RetrievalMode,
    RetrievalRunListResponse,
    RetrievalRunRecord,
)
from app.services.embedding_service import EmbeddingInputError, embed_query
from app.services.qdrant_service import (
    QdrantCollectionError, QdrantConfigurationError, index_points_present,
    is_qdrant_configured, search_project_chunks,
)
from app.services.retrieval_run_service import (
    complete_retrieval_run,
    fail_retrieval_run,
    list_project_retrieval_runs,
    start_retrieval_run,
)
from app.services.storage_compat_service import get_project_record, get_rag_chunks


logger = logging.getLogger(__name__)


class RetrievalProjectNotFoundError(Exception):
    """Raised when a project cannot be found for retrieval."""


class RetrievalValidationError(Exception):
    """Raised when a retrieval request is invalid."""


def list_project_chunks(project_id: str) -> RagChunkListResponse:
    if get_project_record(project_id) is None:
        raise RetrievalProjectNotFoundError("Project not found.")
    records = get_rag_chunks(project_id)
    chunks = [RagChunk(**record) for record in records]
    index_status, _, _ = _vector_index(project_id, records, read_source_snapshot(project_id))
    return RagChunkListResponse(
        project_id=project_id,
        total_chunks=len(chunks),
        vector_index_status=index_status,
        chunks=chunks,
    )


def list_retrieval_runs(
    project_id: str,
    limit: int = 50,
) -> RetrievalRunListResponse:
    if get_project_record(project_id) is None:
        raise RetrievalProjectNotFoundError("Project not found.")
    records = [
        RetrievalRunRecord(**record)
        for record in list_project_retrieval_runs(project_id, limit)
    ]
    return RetrievalRunListResponse(
        project_id=project_id,
        total_runs=len(records),
        runs=records,
    )


def retrieve_project_chunks(
    project_id: str,
    request: RetrieveRequest,
) -> RetrieveResponse:
    if get_project_record(project_id) is None:
        raise RetrievalProjectNotFoundError("Project not found.")

    query = request.query.strip()
    if not query:
        raise RetrievalValidationError("Query must not be empty.")

    top_k = max(1, min(request.top_k, 12))
    evidence_search = request.purpose == "evidence_search"
    mode = request.retrieval_mode or (_evidence_search_mode(query) if evidence_search else _route_mode(query))
    if evidence_search and len(query) > 1000:
        raise RetrievalValidationError("Evidence queries must be at most 1,000 characters.")
    filters = {
        key: value
        for key, value in {
            "platform": request.platform,
            "slot": request.slot,
            "source_type": request.source_type,
        }.items()
        if value is not None
    }
    if evidence_search:
        filters["purpose"] = request.purpose
    started_at = perf_counter()
    run_id = start_retrieval_run(
        project_id=project_id,
        query=query,
        retrieval_mode=mode.value,
        requested_top_k=top_k,
        applied_filters=filters,
    )

    try:
        if mode == RetrievalMode.METRIC_DIRECT and not evidence_search:
            response = _metric_direct_response(project_id, query, run_id)
            response.retrieval_latency_ms = _complete_run(
                run_id,
                started_at,
                candidate_count=0,
                results=[],
            )
            return response

        from app.services.evidence_window import requested_verbal_window
        window_seconds = requested_verbal_window(query)
        records = get_rag_chunks(project_id)
        source_snapshot = read_source_snapshot(project_id)
        index_status, compatibility, point_ids = _vector_index(project_id, records, source_snapshot)
        initial_snapshot = _evidence_snapshot(records)
        allowed_ids = set(point_ids)
        evidence_records, lexical_texts, invalid_sources = _eligible_source_records(
            records, project_id, source_snapshot, request, window_seconds, allowed_ids,
        )
        source_filter = None if request._source_types_by_slot else _semantic_source_filter(request.source_type, mode, evidence_records)
        if source_filter is not None:
            evidence_records = [row for row in evidence_records if row["source_type"] == source_filter]

        semantic_results = []
        searchable = [row["qdrant_point_id"] for row in evidence_records
                      if row.get("qdrant_point_id") in allowed_ids]
        if index_status == "ready" and compatibility is not None and searchable:
            try:
                semantic_results = _semantic_results(
                    project_id=project_id, query=query, mode=mode, top_k=top_k,
                    platform=request.platform, slot=request.slot, source_type=source_filter,
                    compatibility=compatibility, point_ids=searchable,
                )
            except (ApiException, QdrantCollectionError, QdrantConfigurationError) as exc:
                exc.failure = Failure("INDEX_INCOMPATIBLE" if isinstance(exc, QdrantCollectionError)
                                      else "VECTOR_STORE_UNAVAILABLE", "retrieval", "vector_search",
                                      "Vector search is temporarily unavailable.")
                if evidence_search:
                    raise
                report_failure(logger, "retrieval.vector_search_degraded", exc.failure, exc,
                               level=logging.WARNING, project_id=project_id, retrieval_run_id=run_id)
                index_status = "unavailable"

        raw_match_count = len(semantic_results)
        semantic_results = _validated_vector_matches(evidence_records, semantic_results)
        invalid_vector_hits = raw_match_count - len(semantic_results)
        generated = build_hybrid_candidates(query, evidence_records, semantic_results)
        candidates = eligible_candidates(generated, query, lexical_texts, vector_only=evidence_search)
        model = get_settings().embedding_model_name
        comparative = not evidence_search and _comparative_request(query, request, source_snapshot)
        ranked = rerank_candidates(
            candidates, mode=mode, top_k=top_k, evidence_search=evidence_search,
            comparative=comparative, embedding_model=model,
        )
        limitations = []
        if not evidence_search and index_status == "unavailable":
            limitations.append("Vector retrieval was unavailable. Only compatible lexical and canonical evidence could be considered.")
        if not evidence_search and not ranked:
            limitations.append("No passage met relevance selection for the requested scope.")
        if comparative:
            selected_slots = {row.candidate.slot for row in ranked}
            available_slots = {row["slot"] for row in evidence_records}
            for missing_slot in sorted(COMPARISON_SLOTS - selected_slots):
                label = f"Content {missing_slot[-1]}"
                if missing_slot in available_slots:
                    limitations.append(f"Insufficient retrieved support selected for {label}. Source passages exist in this scope.")
                else:
                    limitations.append(f"No eligible source passage was available for {label} in this scope.")
        results = [_retrieved_chunk(item) for item in ranked]
        if evidence_records and (
            _evidence_snapshot(get_rag_chunks(project_id)) != initial_snapshot
            or read_source_snapshot(project_id) != source_snapshot
        ):
            raise RetrievalValidationError("Source evidence changed during search. Please retry.")
        if evidence_search:
            for rank, (result, item) in enumerate(zip(results, ranked, strict=True), 1):
                result.match_details = RetrievalMatchDetails(rank=rank, vector_match=True,
                    semantic_similarity=item.candidate.semantic_score,
                    keyword_overlap=item.candidate.keyword_overlap_score,
                    matching_terms=matching_query_terms(query, item.candidate.text),
                    contributions={"semantic": SEMANTIC_WEIGHT * item.candidate.semantic_score,
                        "keyword": KEYWORD_WEIGHT * item.candidate.keyword_overlap_score,
                        "source": SOURCE_TYPE_WEIGHT * item.source_type_boost})

        duration_ms = _complete_run(
            run_id,
            started_at,
            candidate_count=len(candidates),
            results=results,
        )
        logger.info(
            "Retrieval completed project_id=%s run_id=%s mode=%s stored=%d scope_excluded=%d "
            "invalid_sources=%d invalid_vector_hits=%d generated=%d signal_excluded=%d eligible=%d selected=%d",
            project_id, run_id, mode.value, len(records),
            len(records) - invalid_sources - len(evidence_records),
            invalid_sources, invalid_vector_hits, len(generated), len(generated) - len(candidates),
            len(candidates), len(results),
            extra={"ranking_policy_version": RANKING_POLICY_VERSION},
        )
        return RetrieveResponse(
            purpose=request.purpose,
            diagnostics=RetrievalDiagnostics(policy_version=RANKING_POLICY_VERSION, embedding_model=model,
                embedding_version=compatibility.version if compatibility else None,
                vector_index_status=index_status,
                vector_matches=len({r["payload"]["chunk_id"] for r in semantic_results}),
                eligible_candidates=len(candidates),
                returned_by_slot={slot: sum(c.slot == slot for c in results) for slot in ("content_1", "content_2")},
                weights={"semantic": SEMANTIC_WEIGHT, "keyword": KEYWORD_WEIGHT,
                    "source": SOURCE_TYPE_WEIGHT}) if evidence_search else None,
            project_id=project_id,
            query=query,
            retrieval_mode=mode,
            retrieval_run_id=run_id,
            retrieval_latency_ms=duration_ms,
            evidence_limitations=(
                (["Relevance scores rank source passages; they are not answer confidence or proof of support."] if evidence_search else [])
                + ([_INDEX_LIMITATIONS[index_status]] if index_status != "ready" else [])
                + (["Some vector matches were excluded because source identity, revision or embedding compatibility could not be verified."] if invalid_vector_hits else [])
                +
                (["Whole segments crossing the requested verbal window are excluded; word-level clipping is unavailable."] if window_seconds is not None else [])
                + limitations
            ),
            structured_metadata_used=False,
            applied_platform=request.platform,
            applied_slot=request.slot,
            applied_source_type=request.source_type,
            total_results=len(results),
            results=results,
        )
    except Exception as exc:
        failure = classify_failure(exc, Failure("RETRIEVAL_FAILED", "retrieval", "execute",
                                                "Could not retrieve project evidence."))
        duration_ms = _duration_ms(started_at)
        fail_retrieval_run(
            run_id,
            error_code=failure.code,
            duration_ms=duration_ms,
        )
        report_failure(logger, "retrieval.failed", failure, exc, project_id=project_id,
                       retrieval_run_id=run_id, duration_ms=duration_ms)
        raise


def _comparative_request(query: str, request: RetrieveRequest, snapshot: SourceSnapshot) -> bool:
    if request.slot is not None:
        return False
    if request.platform is not None and len({
        slot for _, slot, platform in snapshot.revisions if platform == request.platform
    }) < 2:
        return False
    if request._comparative is not None:
        return request._comparative
    both = re.search(r"\b(?:both|each)\b", query, re.IGNORECASE)
    target, reference = parse_target_reference_slots(query)
    if target and reference is None and not both:
        return False
    return bool(both or re.search(
        r"\b(?:compare|contrast|versus|vs|than|differences?|similarities)\b", query, re.IGNORECASE,
    ))


def _evidence_snapshot(records: list[dict[str, Any]]) -> str:
    return hash_payload(sorted((str(r.get("chunk_id")), hash_payload(r)) for r in records))


_INDEX_LIMITATIONS = {
    "pending": "Vector indexing is pending.",
    "reindex_required": "Vector search requires rebuilding this project's evidence index.",
    "unavailable": "The evidence vector index is unavailable.",
}


def _vector_index(
    project_id: str, records: list[dict[str, Any]], snapshot: SourceSnapshot,
) -> tuple[VectorIndexStatus, IndexCompatibility | None, list[str]]:
    if not records:
        return "pending", None, []
    if not any(row.get("qdrant_point_id") for row in records):
        return "pending", None, []
    if not all(str(row.get("embedding_model_version", "")).startswith("index-v1:") for row in records):
        return "reindex_required", None, []
    if not is_qdrant_configured():
        return "unavailable", None, []
    try:
        compatibility = IndexCompatibility.current()
        point_ids = published_point_ids(project_id, records, snapshot, compatibility)
        if not point_ids or not index_points_present(records, compatibility):
            return "reindex_required", compatibility, []
    except Exception as exc:
        report_failure(logger, "retrieval.readiness_unavailable", classify_failure(exc, Failure(
            "VECTOR_STORE_UNAVAILABLE", "retrieval", "index_readiness", "Vector index readiness is unavailable.")),
            exc, level=logging.WARNING, project_id=project_id)
        return "unavailable", None, []
    return "ready", compatibility, point_ids


def _validated_vector_matches(records, matches):
    """Bind scores to the exact point and authoritative SQL payload before reranking."""
    by_id = {row.get("qdrant_point_id"): row for row in records if row.get("qdrant_point_id")}
    valid = []
    for match in matches:
        point_id = match.get("point_id")
        row = by_id.get(point_id)
        score = match.get("score")
        if row is None or isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
            continue
        if matches_point(row, match.get("payload"), point_id):
            valid.append(match)
    return valid


def retrieve_balanced_evidence(
    project_id: str,
    message: str,
    target_slot: str | None = None,
    reference_slot: str | None = None,
    top_k: int = 12,
) -> RetrieveResponse:
    del target_slot, reference_slot
    return retrieve_project_chunks(
        project_id,
        RetrieveRequest(
            query=message,
            top_k=top_k,
            retrieval_mode=RetrievalMode.BALANCED_COMPARE,
        ),
    )


def _route_mode(query: str) -> RetrievalMode:
    intent = classify_question(query)
    return get_retrieval_plan(intent, query)["mode"]


def _evidence_search_mode(query: str) -> RetrievalMode:
    """Preserve the Evidence panel's search presets independently of Assistant routing."""
    text = " ".join(query.casefold().split()).replace("-", " ")
    def includes(*terms: str) -> bool:
        return any(term in text for term in terms)

    if includes("missing", "unavailable", "metadata"):
        return RetrievalMode.METRIC_DIRECT
    if includes("score", "insight summary", "strengths", "weaknesses"):
        return RetrievalMode.STRATEGY_RECOMMENDATION
    if includes("rewrite", "caption", "opening", "hook", "first seconds", "first 5 seconds", "first five seconds", "first few seconds"):
        return RetrievalMode.HOOK_FOCUSED
    if includes("engagement rate", "views", "likes", "comments", "metrics", "follower count") and not includes("why", "explain", "reason"):
        return RetrievalMode.METRIC_DIRECT
    if includes("why", "outperform", "performed better", "stronger engagement", "more engagement", "compare", "performance"):
        return RetrievalMode.BALANCED_COMPARE
    if includes("improve", "improvement", "suggest", "recommendation", "make better", "based on"):
        return RetrievalMode.STRATEGY_RECOMMENDATION
    if includes("facebook", "meta", "cross post", "combined engagement", "engagement rate", "views", "likes",
                "comments", "metrics", "follower count", "creator", "followers", "subscribers", "who is", "upload date",
                "duration", "posted"):
        return RetrievalMode.METRIC_DIRECT
    return RetrievalMode.TRANSCRIPT_DEEP


def _metric_direct_response(
    project_id: str,
    query: str,
    run_id: str | None,
) -> RetrieveResponse:
    logger.info(
        "Structured metadata retrieval selected project_id=%s run_id=%s mode=%s",
        project_id,
        run_id,
        RetrievalMode.METRIC_DIRECT.value,
    )
    return RetrieveResponse(
        project_id=project_id,
        query=query,
        retrieval_mode=RetrievalMode.METRIC_DIRECT,
        retrieval_run_id=run_id,
        structured_metadata_used=True,
        total_results=0,
        results=[],
    )


def _eligible_source_records(
    records: list[dict[str, Any]], project_id: str, snapshot: SourceSnapshot,
    request: RetrieveRequest, window_seconds: float | None, published_ids: set[str],
) -> tuple[list[dict[str, Any]], dict[str, str], int]:
    evidence_search = request.purpose == "evidence_search"
    from app.services.evidence_window import requires_verbal_timing

    timing_required = not evidence_search and requires_verbal_timing(request.query)
    source_by_content: dict[tuple[str, str, str], SourceEvidence] = {}
    eligible = []
    lexical_texts = {}
    invalid_sources = 0
    for row in records:
        kind = row.get("source_type")
        if (
            (request.platform is not None and row.get("platform") != request.platform)
            or (request.slot is not None and row.get("slot") != request.slot)
            or (request.source_type is not None and kind != request.source_type)
            or (request._source_types_by_slot and kind != request._source_types_by_slot.get(row.get("slot")))
            or (not evidence_search and kind not in ANALYTICAL_SOURCES)
        ):
            continue
        if not snapshot.owns(row, project_id) or not row.get("chunk_id") or not row.get("citation_label"):
            invalid_sources += 1
            continue
        if kind == "metadata":
            # Only the verified current manifest can supply assembled metric
            # passages. The Assistant already has canonical structured facts.
            if row.get("qdrant_point_id") in published_ids and valid_timing(
                kind, row.get("start_time"), row.get("end_time"), None,
            ):
                eligible.append(row)
            else:
                invalid_sources += 1
            continue
        if window_seconds is not None or timing_required:
            if kind not in VERBAL_SOURCES:
                if not evidence_search:
                    continue
            else:
                start, end = row.get("start_time"), row.get("end_time")
                if start is None or end is None or not valid_timing(kind, start, end, window_seconds):
                    continue
        key = (row["content_id"], row["slot"], row["platform"])
        if key not in source_by_content and key in snapshot.contents:
            source_by_content[key] = SourceEvidence(snapshot.contents[key])
        source = source_by_content.get(key)
        text = source.lexical_text(row) if source is not None else None
        if text is None:
            invalid_sources += 1
            continue
        eligible.append(row)
        lexical_texts[row["chunk_id"]] = text
    return eligible, lexical_texts, invalid_sources


def _semantic_source_filter(
    requested_source_type: str | None,
    mode: RetrievalMode,
    evidence_records: list[dict[str, Any]],
) -> str | None:
    if requested_source_type is not None:
        return requested_source_type
    if mode == RetrievalMode.TRANSCRIPT_DEEP and any(
        record.get("source_type") == "transcript" for record in evidence_records
    ):
        return "transcript"
    return None


def _semantic_results(
    *,
    project_id: str,
    query: str,
    mode: RetrievalMode,
    top_k: int,
    platform: str | None,
    slot: str | None,
    source_type: str | None,
    compatibility: IndexCompatibility,
    point_ids: list[str],
) -> list[dict[str, Any]]:
    candidate_limit = min(max(top_k * 3, 12), 36)
    searches: list[tuple[str, str | None]] = [(query, slot)]

    if slot is None and mode in {
        RetrievalMode.BALANCED_COMPARE,
        RetrievalMode.STRATEGY_RECOMMENDATION,
    }:
        searches = [(query, "content_1"), (query, "content_2")]
    if mode == RetrievalMode.HOOK_FOCUSED:
        searches.append((f"{query} hook opening first seconds", slot))
    elif mode == RetrievalMode.STRATEGY_RECOMMENDATION:
        searches.append((f"{query} strengths weaknesses hook caption CTA", slot))

    results: list[dict[str, Any]] = []
    # One authorized retrieval plan uses one embedding space and preprocessing
    # policy. Content filters change the search, not its input vector.
    vectors: dict[str, list[float]] = {}
    for search_query, search_slot in searches:
        if search_query not in vectors:
            try:
                vectors[search_query] = embed_query(search_query)
            except EmbeddingInputError as exc:
                raise RetrievalValidationError(
                    f"Search query exceeds the embedding input budget. Shorten the question. {exc}"
                ) from exc
        results.extend(
            search_project_chunks(
                project_id=project_id,
                query_vector=vectors[search_query],
                top_k=candidate_limit,
                platform=platform,
                slot=search_slot,
                source_type=source_type,
                compatibility=compatibility,
                point_ids=point_ids,
            )
        )
    return results


def _retrieved_chunk(item: RankedCandidate) -> RetrievedChunk:
    candidate: HybridCandidate = item.candidate
    return RetrievedChunk(
        evidence_revision=candidate.evidence_revision,
        chunk_id=candidate.chunk_id,
        content_id=candidate.content_id,
        slot=candidate.slot,
        platform=candidate.platform,
        source_type=candidate.source_type,
        score=item.final_score,
        chunk_index=candidate.chunk_index,
        start_time=candidate.start_time,
        end_time=candidate.end_time,
        title=candidate.title,
        creator=candidate.creator,
        citation_label=candidate.citation_label,
        text=candidate.text,
    )


def _complete_run(
    run_id: str | None,
    started_at: float,
    *,
    candidate_count: int,
    results: list[RetrievedChunk],
) -> int:
    duration_ms = _duration_ms(started_at)
    complete_retrieval_run(
        run_id,
        candidate_count=candidate_count,
        result_chunk_ids=[chunk.chunk_id for chunk in results if chunk.chunk_id],
        duration_ms=duration_ms,
    )
    return duration_ms


def _duration_ms(started_at: float) -> int:
    return max(0, round((perf_counter() - started_at) * 1000))

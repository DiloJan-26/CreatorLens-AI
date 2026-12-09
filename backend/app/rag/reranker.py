"""Relevance scoring and bounded passage selection for the two retrieval interfaces."""

from dataclasses import dataclass

from app.rag.hybrid_search import HybridCandidate
from app.schemas.retrieval import RetrievalMode


RANKING_POLICY_VERSION = "relevance-first-v1"
SEMANTIC_WEIGHT = 0.55
KEYWORD_WEIGHT = 0.25
SOURCE_TYPE_WEIGHT = 0.10

# Provisional assistant selection guards tested on the configured BGE model.
GUARDED_MODEL = "BAAI/bge-small-en-v1.5"
MIN_SEMANTIC_SUPPORT = 0.45
CORROBORATED_ANCHOR = 0.70
MIN_SEMANTIC_WITH_ANCHOR = 0.55
COVERAGE_SCORE_GAP = 0.02
COMPARISON_SLOTS = frozenset({"content_1", "content_2"})


@dataclass(frozen=True)
class RankedCandidate:
    candidate: HybridCandidate
    final_score: float
    source_type_boost: float = 0.0


SOURCE_TYPE_BOOSTS: dict[RetrievalMode, dict[str, float]] = {
    RetrievalMode.METRIC_DIRECT: {"metadata": 1.0, "description": 0.3, "hook": 0.2, "transcript": 0.2},
    RetrievalMode.HOOK_FOCUSED: {"hook": 1.0, "transcript": 0.85, "description": 0.5, "metadata": 0.25},
    RetrievalMode.BALANCED_COMPARE: {"hook": 1.0, "transcript": 0.9, "description": 0.8, "metadata": 0.7},
    RetrievalMode.TRANSCRIPT_DEEP: {"transcript": 1.0, "hook": 0.7, "description": 0.4, "metadata": 0.25},
    RetrievalMode.STRATEGY_RECOMMENDATION: {"hook": 1.0, "transcript": 1.0, "description": 0.9, "metadata": 0.8},
}


def rerank_candidates(
    candidates: list[HybridCandidate],
    *,
    mode: RetrievalMode,
    top_k: int,
    evidence_search: bool = False,
    comparative: bool = False,
    embedding_model: str = GUARDED_MODEL,
) -> list[RankedCandidate]:
    return select_evidence(
        rank_relevance(candidates, mode=mode, evidence_search=evidence_search),
        top_k=top_k, evidence_search=evidence_search, comparative=comparative,
        apply_bge_guard=embedding_model == GUARDED_MODEL,
    )


def rank_relevance(
    candidates: list[HybridCandidate], *, mode: RetrievalMode, evidence_search: bool,
) -> list[RankedCandidate]:
    if evidence_search:
        preferences = SOURCE_TYPE_BOOSTS[mode]
        ranked = []
        for candidate in candidates:
            if candidate.semantic_score <= 0:
                continue
            source = preferences.get(candidate.source_type, 0.0)
            score = (
                SEMANTIC_WEIGHT * candidate.semantic_score
                + KEYWORD_WEIGHT * candidate.keyword_overlap_score
                + SOURCE_TYPE_WEIGHT * source
            )
            ranked.append(RankedCandidate(candidate, score, source))
        return sorted(ranked, key=lambda row: (-row.final_score, row.candidate.chunk_id))

    return sorted(
        (RankedCandidate(c, c.semantic_score or c.grounded_keyword_overlap) for c in candidates),
        key=lambda row: (
            row.candidate.semantic_score == 0,
            -row.final_score,
            row.candidate.chunk_id,
        ),
    )


def select_evidence(
    ranked: list[RankedCandidate], *, top_k: int, evidence_search: bool,
    comparative: bool, apply_bge_guard: bool,
) -> list[RankedCandidate]:
    limit = max(1, min(top_k, 12))
    minimum = MIN_SEMANTIC_SUPPORT
    if not evidence_search and apply_bge_guard and any(
        row.candidate.semantic_score >= CORROBORATED_ANCHOR and row.candidate.grounded_keyword_overlap > 0
        for row in ranked
    ):
        minimum = MIN_SEMANTIC_WITH_ANCHOR

    distinct = []
    seen = set()
    for row in ranked:
        candidate = row.candidate
        if not evidence_search and candidate.grounded_keyword_overlap <= 0 and (
            candidate.semantic_score <= 0 or apply_bge_guard and candidate.semantic_score < minimum
        ):
            continue
        key = _passage_key(candidate)
        if key not in seen:
            seen.add(key)
            distinct.append(row)
    selected = distinct[:limit]
    if evidence_search or not comparative or limit < 2 or len(distinct) <= limit:
        return selected

    # Preserve the strongest passages. Coverage can replace only the last
    # position with comparable, already eligible evidence from the other slot.
    represented = {row.candidate.slot for row in selected}
    if len(represented) == 1 and represented <= COMPARISON_SLOTS and selected[-1].candidate.semantic_score > 0:
        for alternative in distinct[limit:]:
            if alternative.final_score + COVERAGE_SCORE_GAP < selected[-1].final_score:
                break
            if alternative.candidate.slot in COMPARISON_SLOTS - represented and alternative.candidate.semantic_score > 0:
                selected[-1] = alternative
                break
    return selected


def _passage_key(candidate: HybridCandidate) -> tuple[object, ...]:
    if not candidate.content_id:
        return (candidate.chunk_id,)
    identity = (
        candidate.content_id, candidate.slot, candidate.platform, candidate.evidence_revision, candidate.text,
    )
    if candidate.start_time is None and candidate.end_time is None:
        # Distinct untimed positions cannot be proven to be the same occurrence.
        return (*identity, candidate.source_type, candidate.chunk_index)
    return (*identity, candidate.start_time, candidate.end_time)

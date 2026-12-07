from dataclasses import dataclass, replace
import math
import re
from typing import Any


TOKEN_PATTERN = re.compile(r"[a-z0-9]+(?:'[a-z0-9]+)?")
STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "how",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "what",
        "which",
        "who",
        "why",
        "with",
    }
)


# These words can describe the request shape without providing a search topic.
# The ranker's existing lexical score is preserved for candidates already admitted.
ROUTING_TERMS = frozenset("""
    compare comparison describe discuss explain tell show find summarize summarise summary
    identify give analyze analyse based please using use can could would should speak says said talking talk
    about between both each other same different difference differences video videos clip clips
    content contents slot first second one two opening openings hook hooks intro introduction
    beginning seconds transcript transcripts caption captions description descriptions
    recommendation recommendations recommend rewrite improve improvement suggestions strengths
    weakness weaknesses cta footage passage passages evidence sources topic topics
""".split())


def lexical_query_terms(query: str) -> set[str]:
    return _meaningful_tokens(query) - ROUTING_TERMS


def eligible_candidates(
    candidates: list["HybridCandidate"], query: str, source_texts: dict[str, str], *, vector_only: bool,
) -> list["HybridCandidate"]:
    if vector_only:
        return [candidate for candidate in candidates if candidate.semantic_score > 0]

    query_terms = lexical_query_terms(query)
    eligible = []
    for candidate in candidates:
        matches = query_terms.intersection(_meaningful_tokens(source_texts.get(candidate.chunk_id, "")))
        if candidate.semantic_score > 0 or matches:
            overlap = len(matches) / len(query_terms) if query_terms else 0.0
            eligible.append(replace(candidate, grounded_keyword_overlap=overlap))
    return eligible


@dataclass(frozen=True)
class HybridCandidate:
    chunk_id: str
    content_id: str | None
    slot: str | None
    platform: str
    source_type: str
    chunk_index: int | None
    start_time: float | None
    end_time: float | None
    title: str | None
    creator: str | None
    citation_label: str
    text: str
    semantic_score: float
    keyword_overlap_score: float
    evidence_revision: str | None = None
    grounded_keyword_overlap: float = 0.0


def matching_query_terms(query: str, text: str) -> list[str]:
    return sorted(_meaningful_tokens(query).intersection(_meaningful_tokens(text)))


def keyword_overlap_score(query: str, text: str) -> float:
    query_tokens = _meaningful_tokens(query)
    if not query_tokens:
        return 0.0

    text_tokens = _meaningful_tokens(text)
    if not text_tokens:
        return 0.0

    overlap = query_tokens.intersection(text_tokens)
    return len(overlap) / len(query_tokens)


def build_hybrid_candidates(
    query: str,
    evidence_records: list[dict[str, Any]],
    semantic_results: list[dict[str, Any]],
) -> list[HybridCandidate]:
    semantic_scores: dict[str, float] = {}
    for result in semantic_results:
        payload = result.get("payload")
        if not isinstance(payload, dict):
            continue
        score = _number(result.get("score"))
        chunk_id = _text(payload.get("chunk_id"))
        if chunk_id is not None:
            semantic_scores[chunk_id] = max(semantic_scores.get(chunk_id, 0.0), score)

    candidates: list[HybridCandidate] = []
    for record in evidence_records:
        chunk_id = _text(record.get("chunk_id"))
        platform = _text(record.get("platform"))
        source_type = _text(record.get("source_type"))
        citation_label = _text(record.get("citation_label"))
        # Keep exact stored passage text for source validation and citations.
        text = record.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        if not all((chunk_id, platform, source_type, citation_label, text)):
            continue

        semantic_score = semantic_scores.get(chunk_id, 0.0)
        candidates.append(
            HybridCandidate(
                evidence_revision=_text(record.get("evidence_revision")),
                chunk_id=chunk_id,
                content_id=_text(record.get("content_id")),
                slot=_text(record.get("slot")),
                platform=platform,
                source_type=source_type,
                chunk_index=_integer(record.get("chunk_index")),
                start_time=_number_or_none(record.get("start_time")),
                end_time=_number_or_none(record.get("end_time")),
                title=_text(record.get("title")),
                creator=_text(record.get("creator")),
                citation_label=citation_label,
                text=text,
                semantic_score=semantic_score,
                keyword_overlap_score=keyword_overlap_score(query, text),
            )
        )
    return candidates


def _meaningful_tokens(value: str) -> set[str]:
    return {
        token
        for token in TOKEN_PATTERN.findall(value.lower())
        if token not in STOP_WORDS and len(token) > 1
    }


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _integer(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def _number(value: object) -> float:
    number = _number_or_none(value)
    if number is None or not math.isfinite(number):
        return 0.0
    return max(0.0, min(number, 1.0))


def _number_or_none(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    return float(value) if isinstance(value, int | float) else None

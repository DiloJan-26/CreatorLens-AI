"""Finalize scoped, source-checked citations once for all Assistant consumers."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json

from app.models.chat import Citation


CITATION_LIMIT = 20
RETRIEVED_CHAR_LIMIT = 14_000
_TEXT_SOURCES = {"opening", "hook", "transcript", "description"}


class EvidenceBudgetError(Exception):
    """The required prompt and canonical references cannot fit the input limit."""


def citation_identity(source: Citation | dict) -> tuple:
    fields = ("project_id", "content_id", "evidence_revision", "evidence_id")
    if isinstance(source, dict):
        return tuple(source.get(field) for field in fields)
    return tuple(getattr(source, field) for field in fields)


def _binding(citation: Citation) -> tuple:
    return (
        citation.slot, citation.platform, citation.source_type, citation.start_time,
        citation.end_time, citation.text,
    )


def bind_citations(citations: list[Citation]) -> tuple[list[Citation], int]:
    """Deduplicate repeated source IDs, reject conflicting bindings, and disambiguate labels."""
    groups = defaultdict(list)
    for citation in citations:
        groups[citation_identity(citation)].append(citation)

    unique = [rows[0] for rows in groups.values() if len({_binding(c) for c in rows}) == 1]
    counts = Counter(c.citation_label for c in unique)
    occupied = {label for label, count in counts.items() if count == 1 and label.strip()}
    bound = []
    for citation in unique:
        if counts[citation.citation_label] != 1 or not citation.citation_label.strip():
            identity = json.dumps(citation_identity(citation), ensure_ascii=False)
            suffix = sha256(identity.encode("utf-8")).hexdigest()[:12]
            label = f"{citation.citation_label or 'Source'} [{suffix}]"
            while label in occupied:
                label += "#"
            occupied.add(label)
            citation = citation.model_copy(update={"citation_label": label})
        bound.append(citation)
    return bound, len(citations) - len(unique)


def _timed_key(citation: Citation) -> tuple:
    return (
        citation.project_id, citation.content_id, citation.slot, citation.platform, citation.evidence_revision,
        citation.start_time, citation.end_time, citation.text,
    )


def reduce_redundant_passages(retrieved: list[Citation]) -> tuple[list[Citation], int]:
    """Cover exact timed hook/transcript duplicates at the context boundary.

    T04 already removes such pairs among its normal ranked results. This also
    handles repeated results supplied across the context boundary. Keep separate
    IDs for same-type occurrences, including split chunks with parent timestamps.
    """
    kept = []
    seen: dict[tuple, str] = {}
    for citation in retrieved:
        if citation.source_type in {"hook", "transcript"} and citation.start_time is not None and citation.end_time is not None:
            key = _timed_key(citation)
            previous = seen.setdefault(key, citation.source_type)
            if previous != citation.source_type:
                continue
        kept.append(citation)
    return kept, len(retrieved) - len(kept)


@dataclass(frozen=True)
class EvidenceManifest:
    project_id: str
    scope: tuple[str, ...]
    snapshot: str | None
    entries: tuple[Citation, ...]
    catalog: str
    retrieved_context: str
    input_bytes: int
    ranked_slots: tuple[str, ...]
    omitted_slots: tuple[str, ...]
    omitted_by_budget: int
    removed_redundant: int

    @property
    def source_balance(self) -> dict[str, int]:
        counts = Counter(c.slot for c in self.entries if c.score is not None)
        return {slot: counts[slot] for slot in ("content_1", "content_2")}

    @property
    def diagnostics(self) -> dict:
        return dict(
            requested_slots=list(self.scope),
            ranked_supported_slots=list(self.ranked_slots),
            presented_retrieved_slots=[slot for slot, count in self.source_balance.items() if count],
            presented_text_slots=sorted({c.slot for c in self.entries if c.source_type in _TEXT_SOURCES and c.slot}),
            budget_omitted_slots=list(self.omitted_slots),
            budget_omitted=self.omitted_by_budget,
            redundant_removed=self.removed_redundant,
            catalog_entries=len(self.entries),
            catalog_bytes=len(self.catalog.encode("utf-8")),
            provider_message_bytes=self.input_bytes,
        )


def _json_entry(citation: Citation) -> str:
    return json.dumps(citation.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))


def _preview_block(index: int, citation: Citation) -> str:
    return f"[Source {index}] {citation.citation_label}\n{citation.text}"


def finalize_manifest(
    *, project_id: str, scope: tuple[str, ...], snapshot: str | None, canonical: list[Citation],
    retrieved: list[Citation], base_bytes: int, byte_limit: int, comparative: bool,
    removed_redundant: int = 0,
    operation_sources: dict[int, list[Citation]] | None = None,
) -> EvidenceManifest:
    allowed = [c for c in retrieved if c.project_id == project_id and c.slot in scope]
    ranked_slots = tuple(sorted({c.slot for c in allowed}))
    unique, duplicate_count = reduce_redundant_passages(allowed)
    canonical_json = [_json_entry(c) for c in canonical]
    candidates = [_json_entry(c) for c in unique]
    canonical_bytes = sum(len(value.encode("utf-8")) for value in canonical_json)
    candidate_bytes = [len(value.encode("utf-8")) for value in candidates]
    block_lengths = [len(_preview_block(1, c)) - 1 for c in unique]

    def fits(selection: list[int]) -> bool:
        count = len(canonical_json) + len(selection)
        if count > CITATION_LIMIT:
            return False
        size = base_bytes + canonical_bytes + max(0, count - 1)
        size += sum(candidate_bytes[i] for i in selection)
        if size > byte_limit:
            return False
        return (
            sum(block_lengths[i] + len(str(n)) for n, i in enumerate(selection, 1))
            + 2 * max(0, len(selection) - 1)
        ) <= RETRIEVED_CHAR_LIMIT

    if not fits([]):
        raise EvidenceBudgetError("Required Assistant input exceeds the configured message budget. Shorten the question.")

    selected = []
    if operation_sources:
        positions = {citation_identity(c): index for index, c in enumerate(unique)}
        # Spend the first pass on coverage for each operation and slot. Prefer an
        # already selected passage, then the smallest eligible fitting passage.
        for group in operation_sources.values():
            by_slot = {}
            for citation in group:
                index = positions.get(citation_identity(citation))
                if index is not None:
                    by_slot.setdefault(citation.slot, set()).add(index)
            for choices in by_slot.values():
                if choices.intersection(selected):
                    continue
                for index in sorted(choices, key=lambda i: (candidate_bytes[i], i)):
                    proposed = sorted([*selected, index])
                    if fits(proposed):
                        selected = proposed
                        break
    elif comparative and len(ranked_slots) == 2:
        # Both candidates have already passed T04. Reserve a fitting pair when
        # possible, then present in the original ranking order.
        selected = next((
            [i, j] for i, first in enumerate(unique) for j in range(i+1, len(unique))
            if first.slot != unique[j].slot and fits([i, j])
        ), [])
    for i in range(len(unique)):
        if i not in selected:
            proposed = sorted([*selected, i])
            if fits(proposed):
                selected = proposed

    parts = canonical_json + [candidates[i] for i in selected]
    catalog = "[" + ",".join(parts) + "]"
    omitted = [c for i, c in enumerate(unique) if i not in selected]
    return EvidenceManifest(
        project_id, scope, snapshot, (*canonical, *(unique[i] for i in selected)), catalog,
        "\n\n".join(_preview_block(n, unique[i]) for n, i in enumerate(selected, 1)),
        base_bytes + len(catalog.encode("utf-8")) - 2, ranked_slots,
        tuple(sorted({c.slot for c in omitted})), len(omitted), removed_redundant + duplicate_count,
    )

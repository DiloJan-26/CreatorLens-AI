"""Project validated generated components onto current canonical intelligence."""

from dataclasses import dataclass
import re

from app.llm.grounded_claims import sentiment_uncertainty, supported_bound_metric
from app.llm.source_claims import (
    DEFAULT_EVIDENCE_CLAIM, TEXT_SOURCES, addresses_requested_component, proposed_draft, source_supports,
)
from app.llm.structured_outputs import AnswerSection, ComparisonAnswer, MetricAnswer, MultiPartAnswer, RecommendationAnswer, StructuredAnswer
from app.models.chat import Citation
from app.rag.evidence_manifest import citation_identity
from app.rag.intelligence_context import canonical_answer
from app.rag.routing_answers import analytical_source_limitations


@dataclass
class GroundingResult:
    answer: StructuredAnswer
    warnings: list[str]
    outcome: str
    accepted_components: int = 0
    rejected_components: int = 0


def _binding(source):
    return (*citation_identity(source), source.slot, source.platform, source.source_type,
            source.start_time, source.end_time)


def _valid_catalog(context, citations):
    allowed = {citation_identity(row): row for row in context.get("citations", [])}
    return {
        source.citation_label: source for source in citations
        if source.project_id == context["project_id"]
        and source.model_dump(mode="json") == allowed.get(citation_identity(source))
    }


def _analytical_slots(request, citations):
    if request and request.analytical:
        return request.analytical.slots
    if request:
        return {slot for operation in request.operations for slot in operation.slots}
    return {source.slot for source in citations}


def mark_analytical_insufficiency(answer, context, operation, citations):
    missing = analytical_source_limitations(context, operation, set(), citations)
    reason = "I could not verify the requested analytical conclusion from the presented evidence."
    answer.limitations = list(dict.fromkeys([*answer.limitations, reason, *missing]))
    if isinstance(answer, RecommendationAnswer) and answer.summary.startswith("Source-supported interpretation"):
        answer.summary = reason
        answer.evidence_status = "insufficient_evidence"


def _draft_supported(draft, recommendations, catalog, request):
    action = recommendations.get(draft.recommendation_id)
    if not action or draft.target_content_id != action.target_content_id:
        return False
    if request and not any(op.action == "rewrite" and action.target_slot in op.slots for op in request.operations):
        return False
    owned = {source.evidence_id for source in catalog.values()
             if source.content_id == action.target_content_id and source.source_type in TEXT_SOURCES}
    references = set(draft.source_evidence_ids)
    return references <= owned and references <= set(action.source_evidence_ids) and proposed_draft(draft.text)


def validate_generated_answer(answer, context, question, intent, citations, *, request=None):
    catalog = _valid_catalog(context, citations)
    base = canonical_answer(context, question, intent, list(catalog.values()), request=request)
    if isinstance(base, MultiPartAnswer):
        return _validate_sections(answer, base, context, request, catalog)
    operation = request.analytical if request else None
    if context["status"] != "ready":
        return GroundingResult(base, ["Evidence changed; generated response withheld."], "fallback", rejected_components=1)
    if type(answer) is not type(base) or answer.objective not in {None, base.objective}:
        if operation:
            mark_analytical_insufficiency(base, context, operation, catalog.values())
        return GroundingResult(base, ["Generated answer type or objective conflicts with the canonical request."],
                               "fallback", rejected_components=1)

    warnings = []
    rejected = 0

    def reject(reason):
        nonlocal rejected
        rejected += 1
        if reason not in warnings:
            warnings.append(reason)

    slots = _analytical_slots(request, catalog.values())
    source_type = operation.source_type if operation else None
    claimed_sources = {}
    invalid_labels = set()

    for item in answer.evidence[:len(catalog)]:
        source = catalog.get(item.citation_label)
        if (source is None or _binding(item) != _binding(source)
                or not item.excerpt or item.excerpt not in source.text):
            reject("A generated citation failed source identity, revision, excerpt, or timestamp validation.")
            invalid_labels.add(item.citation_label)
            continue
        claimed_sources[item.citation_label] = source
        if (item.claim != DEFAULT_EVIDENCE_CLAIM
                and not supported_bound_metric(item.claim, context, [source])
                and not source_supports(item.claim, [source], question, slots, source_type)):
            # A bad annotation does not disqualify an independent, verified point
            # about the same source. Generated evidence annotations never render.
            reject("An unsupported generated evidence annotation was withheld.")
    if len(answer.evidence) > len(catalog):
        reject("A generated response exceeded the number of presented sources.")

    def supports(point):
        labels = set(point.citation_labels)
        if not labels <= claimed_sources.keys() or labels & invalid_labels:
            return False
        sources = [claimed_sources[label] for label in point.citation_labels]
        if any(source.slot not in slots for source in sources):
            return False
        if sentiment_uncertainty(point.text) and all(s.source_type == "metadata" for s in sources):
            return True
        if not operation:
            if supported_bound_metric(point.text, context, sources):
                return True
            if request and request.primary.action != "rewrite":
                return False
        return source_supports(point.text, sources, question, slots, source_type)

    seen = set()
    for point in answer.explanation:
        key = (point.text, frozenset(point.citation_labels))
        if key in seen:
            continue
        if not supports(point):
            reject("An explanation was withheld because its cited sources did not establish the claim.")
        elif not addresses_requested_component(point.text, operation.text if operation else question):
            reject("An explanation was withheld because it did not provide the requested attribute or outcome.")
        else:
            base.explanation.append(point)
            seen.add(key)

    if isinstance(answer, ComparisonAnswer):
        if answer.winner != base.winner:
            reject("The generated winner conflicts with the authoritative comparison.")
        if any(reason not in base.key_reasons for reason in answer.key_reasons):
            reject("Free-form comparison reasons require individually cited explanation fields.")
    else:
        if answer.summary != base.summary:
            reject("The generated summary was replaced by the canonical summary.")
        if isinstance(answer, MetricAnswer):
            expected = {(m.slot, m.name): m for m in base.metrics}
            if any(expected.get((m.slot, m.name)) != m for m in answer.metrics):
                reject("Generated metrics conflict with authoritative values, scope, or availability.")

    recommendations = {r.recommendation_id: r for r in getattr(base, "recommendations", [])}
    if any(recommendations.get(r.recommendation_id) != r for r in getattr(answer, "recommendations", [])):
        reject("A generated recommendation conflicts with the authoritative action or its evidence.")

    if isinstance(base, RecommendationAnswer) and answer.hypothetical_draft:
        if _draft_supported(answer.hypothetical_draft, recommendations, catalog, request):
            base.hypothetical_draft = answer.hypothetical_draft
        else:
            reject("The proposed draft is unsupported, misattributed, or asserts an observed outcome.")

    draft_accepted = bool(getattr(base, "hypothetical_draft", None))
    accepted = len(base.explanation) + int(draft_accepted)
    if operation and not accepted:
        mark_analytical_insufficiency(base, context, operation, catalog.values())
        if not rejected:
            reject("No verifiable explanation was returned for the requested analysis.")
    elif operation and operation.comparative:
        supported_slots = {catalog[label].slot for point in base.explanation for label in point.citation_labels}
        notes = analytical_source_limitations(context, operation, supported_slots, catalog.values())
        if notes:
            base.limitations.extend(notes)
            reject("The presented sources did not support every requested comparison slot.")
    if accepted and rejected:
        base.limitations.append("Only independently supported generated components are shown.")

    outcome = "partial" if accepted and rejected else "fallback" if rejected else "accepted"
    return GroundingResult(base, warnings, outcome, accepted, rejected)


_PROJECT_OUTCOME = re.compile(
    r"\b(?:guarantee[sd]?|proved|proves|caused|drove|led to|resulted in|"
    r"audience retention|private analytics|watch time|revenue|conversion rate)\b", re.I,
)
_PROJECT_NUMBER = re.compile(r"(?<!\w)\d+(?:[.,:]\d+)*(?!\w)|https?://|\[[^]]+\]\(", re.I)


def _validate_sections(answer, base, context, request, catalog):
    rejected = 0
    seen = set()
    covered = {}
    for section in answer.sections if isinstance(answer, MultiPartAnswer) else ():
        if not 1 <= section.operation <= len(request.operations):
            rejected += 1
            continue
        op = request.operations[section.operation - 1]
        key = (section.operation, section.kind, section.text.strip())
        if key in seen:
            continue
        labels = set(section.citation_labels)
        sources = [catalog[label] for label in section.citation_labels if label in catalog]
        valid = False
        if op.action == "general":
            valid = (section.kind in {"background", "suggestion"} and not labels and not section.anchor)
        elif op.action == "suggest" and section.kind == "suggestion" and not labels and not section.anchor:
            # A general technique remains useful when the project has no citable evidence.
            valid = not _PROJECT_NUMBER.search(section.text) and not _PROJECT_OUTCOME.search(section.text)
        elif context["status"] == "ready" and (op.retrieves or op.action in {"recommend", "suggest"}):
            allowed = set(context.get("operation_evidence", {}).get(section.operation, []))
            if labels and labels <= allowed and labels <= catalog.keys() and all(
                c.slot in op.slots and c.source_type in TEXT_SOURCES for c in sources
            ):
                if section.kind == "observation":
                    valid = any(section.text.strip() in c.text for c in sources)
                elif section.kind in {"interpretation", "suggestion"}:
                    anchor = section.anchor.strip()
                    valid = bool(anchor and any(anchor in c.text for c in sources)
                                 and not _PROJECT_NUMBER.search(section.text) and not _PROJECT_OUTCOME.search(section.text))
                    contents = ((context.get("summary") or {}).get("intelligence") or {}).get("contents", [])
                    cited_slots = {c.slot for c in sources}
                    for item in contents:
                        creator = item.get("creator")
                        if (item["slot"] not in cited_slots
                                and (re.search(rf"\bContent {item['slot'][-1]}\b", section.text, re.I)
                                     or creator and re.search(r"(?<!\w)" + re.escape(creator) + r"(?!\w)", section.text, re.I))):
                            valid = False
        if valid:
            base.sections.append(section)
            seen.add(key)
            covered.setdefault(section.operation, set()).update(c.slot for c in sources)
        else:
            rejected += 1
    accepted = len(base.sections)
    preserve_multi_part_evidence(base, context, request, list(catalog.values()), covered=covered)
    warnings = ["Some generated components did not match the allowed evidence or request scope."] if rejected else []
    outcome = "partial" if accepted and (rejected or base.limitations) else "accepted" if accepted else "fallback"
    return GroundingResult(base, warnings, outcome, accepted, rejected)


def preserve_multi_part_evidence(answer, context, request, citations, *, covered=None):
    """Keep verified evidence and identify gaps per part when synthesis is incomplete."""
    from app.rag.intelligence_context import evidence_items

    covered = covered or {}
    by_label = {c.citation_label: c for c in citations}
    for index, operation in enumerate(request.operations, start=1):
        if operation.action == "general" and index not in covered:
            answer.limitations.append("The general-knowledge part could not be answered in this response.")
        if not operation.retrieves and operation.action not in {"recommend", "suggest"}:
            continue
        missing = set(operation.slots) - covered.get(index, set())
        if not missing:
            continue
        slots = ", ".join(f"Content {slot[-1]}" for slot in sorted(missing))
        answer.limitations.append(f"Could not verify an answer to part {index} for {slots}.")
        if operation.action in {"recommend", "suggest"}:
            continue
        # Excerpts are identified as such and do not imply a completed analysis.
        for label in context.get("operation_evidence", {}).get(index, []):
            c = by_label.get(label)
            if c is not None and c.slot in missing:
                answer.sections.append(AnswerSection(
                    operation=index, kind="observation", text=c.text[:260].strip(), citation_labels=[label],
                ))
                missing.remove(c.slot)
    used = {label for section in answer.sections for label in section.citation_labels}
    existing = {item.citation_label for item in answer.evidence}
    answer.evidence.extend(evidence_items([c for c in citations if c.citation_label in used - existing]))
    answer.limitations = list(dict.fromkeys(answer.limitations))


def delivered_citations(answer, citations):
    """Keep canonical references and retrieved passages bound to accepted output."""
    points = answer.sections if isinstance(answer, MultiPartAnswer) else answer.explanation
    used = {label for point in points for label in point.citation_labels}
    used.update(label for item in getattr(answer, "recommendations", []) for label in item.citation_labels)
    draft = getattr(answer, "hypothetical_draft", None)
    if draft:
        used.update(c.citation_label for c in citations if c.evidence_id in draft.source_evidence_ids)
    bound = {citation_identity(item) for item in answer.evidence}
    presented = [c for c in citations if citation_identity(c) in bound and (c.score is None or c.citation_label in used)]
    keys = {citation_identity(source) for source in presented}
    answer.evidence = [item for item in answer.evidence if citation_identity(item) in keys]
    return presented

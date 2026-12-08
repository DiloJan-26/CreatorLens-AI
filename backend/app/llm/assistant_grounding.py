"""Project validated generated components onto current canonical intelligence."""

from dataclasses import dataclass

from app.llm.grounded_claims import sentiment_uncertainty, supported_bound_metric
from app.llm.source_claims import (
    DEFAULT_EVIDENCE_CLAIM, TEXT_SOURCES, addresses_requested_component, proposed_draft, source_supports,
)
from app.llm.structured_outputs import ComparisonAnswer, MetricAnswer, RecommendationAnswer, StructuredAnswer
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


def delivered_citations(answer, citations):
    """Keep canonical references and retrieved passages bound to accepted output."""
    used = {label for point in answer.explanation for label in point.citation_labels}
    used.update(label for item in getattr(answer, "recommendations", []) for label in item.citation_labels)
    draft = getattr(answer, "hypothetical_draft", None)
    if draft:
        used.update(c.citation_label for c in citations if c.evidence_id in draft.source_evidence_ids)
    bound = {citation_identity(item) for item in answer.evidence}
    presented = [c for c in citations if citation_identity(c) in bound and (c.score is None or c.citation_label in used)]
    keys = {citation_identity(source) for source in presented}
    answer.evidence = [item for item in answer.evidence if citation_identity(item) in keys]
    return presented

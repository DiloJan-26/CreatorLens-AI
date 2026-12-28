"""Project validated generated components onto current canonical intelligence."""

from collections import Counter
from dataclasses import dataclass, field
import re

from app.llm.grounded_claims import sentiment_uncertainty, supported_bound_metric
from app.llm.source_claims import (
    DEFAULT_EVIDENCE_CLAIM, TEXT_SOURCES, addresses_requested_component, proposed_draft, source_supports,
)
from app.llm.structured_outputs import AnswerSection, ComparisonAnswer, MetricAnswer, MultiPartAnswer, RecommendationAnswer, StructuredAnswer
from app.models.chat import Citation
from app.rag.evidence_manifest import citation_identity
from app.rag.intelligence_context import canonical_answer
from app.rag.query_router import EXACT_WORDING, SLOT_PATTERN, parse_target_reference_slots
from app.rag.routing_answers import analytical_source_limitations


@dataclass
class GroundingResult:
    answer: StructuredAnswer
    warnings: list[str]
    outcome: str
    accepted_components: int = 0
    rejected_components: int = 0
    rejection_reasons: dict[str, int] = field(default_factory=dict)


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

    reasons = Counter()

    def reject(reason, code="unsupported_legacy_component"):
        nonlocal rejected
        rejected += 1
        reasons[code] += 1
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
    return GroundingResult(base, warnings, outcome, accepted, rejected, dict(reasons))


_PROJECT_OUTCOME = re.compile(
    r"\b(?:guarantee[sd]?|proved|proves|causes?|caused|drives?|drove|leads? to|led to|results? in|resulted in|"
    r"audience retention|private analytics|watch time|revenue|conversion rate)\b", re.I,
)
_PROJECT_NUMBER = re.compile(r"(?<!\w)\d+(?:[.,:]\d+)*(?!\w)|https?://|\[[^]]+\]\(", re.I)
_SLOT_LABEL = re.compile(r"\b(?:content|video|clip) ([12])\b", re.I)
_CREATIVE_ACTIONS = {"suggest", "recommend", "rewrite"}
_INTERPRETATION_STOPWORDS = {
    "about", "content", "could", "emphasizes", "frames", "makes", "passage",
    "source", "suggests", "their", "there", "these", "they", "this", "video", "with", "would",
}
_FACTUAL_ASSERTION = re.compile(
    r"\b(?:says?|said|stated?|claimed?|quoted?|published|reported|recorded|shows? that|"
    r"cures?|treats?|prevents?|reduces?|increases?)\b", re.I,
)
_HOOK_RANK = re.compile(r"\b(?:wins?|winner|better|stronger|outperforms?|more effective|superior|more compelling)\b", re.I)
_RANK_UNCERTAINTY = re.compile(
    r"\b(?:cannot|can't|can’t|could not|not enough evidence to|insufficient evidence to|"
    r"no basis to)\s+(?:reliably\s+)?(?:determine|establish|verify|say|conclude|decide|tell|rank)\b",
    re.I,
)
_SPOKEN_OPENING = re.compile(r"\b(?:opens?|begins?|starts?) (?:off )?with\b|\b(?:spoken|first) (?:words|line|sentence)\b", re.I)
_PROPOSAL = re.compile(
    r"\b(?:could|might|try|consider|experiment|test|suggest|propose|option|instead|"
    r"open with|start with|lead with|use|add|move|replace|show|ask|pair|cut|film|introduce)\b", re.I,
)
_QUOTATION = re.compile(r'"([^"\n]+)"|“([^”\n]+)”')
_RHETORICAL_FUNCTION = re.compile(
    r"\b(?:frames?|emphasiz\w*|intro(?:duces?|duction)|opens?|orient\w*|explain\w*|"
    r"approachable|accessible|stakes|tangible|teach\w*|walkthrough|foreground\w*|style|structure|"
    r"contrast\w*|signal\w*|illustrat\w*|connect\w*|organize\w*|position\w*)\b", re.I,
)
_RHETORICAL_CUES = (
    (re.compile(r"\b(?:beginner[- ]friendly|approachable|accessible)\b", re.I),
     re.compile(r"\b(?:basics|beginners?|introduc(?:e|tion)|walk(?:s|ing)? through|step by step|no prior knowledge)\b", re.I)),
    (re.compile(r"\b(?:recurring|returning) series\b", re.I),
     re.compile(r"\b(?:welcome back|another episode|this series|our series)\b", re.I)),
)


def _named_slots(text, context):
    slots = {parse_target_reference_slots(match[0])[0] for match in SLOT_PATTERN.finditer(text)}
    for item in ((context.get("summary") or {}).get("intelligence") or {}).get("contents", []):
        creator = item.get("creator")
        if creator and re.search(r"(?<!\w)" + re.escape(creator) + r"(?!\w)", text, re.I):
            slots.add(item["slot"])
    return slots


def _topic_words(text):
    text = re.sub(r"\bwalk(?:s|ing)?[\s-]+through\b", "walkthrough", text.casefold())
    return {word.removesuffix("s") for word in re.findall(r"[^\W\d_]{4,}", text)
            if word not in _INTERPRETATION_STOPWORDS}


def _supported_interpretation(section, sources, operation, named_slots):
    quotes = [match[1] or match[2] for match in _QUOTATION.finditer(section.text)]
    if any(not any(quote in source.text for source in sources) for quote in quotes):
        return False
    if _FACTUAL_ASSERTION.search(section.text):
        return source_supports(section.text, sources, operation.text, operation.slots)
    anchors = [source for source in sources if section.anchor.strip() in source.text]
    if len(named_slots) == 1:
        anchors = [source for source in anchors if source.slot in named_slots]
    words = _topic_words(section.text)
    return any((bool(_RHETORICAL_FUNCTION.search(section.text)) and words & _topic_words(source.text))
               or any(
        claim.search(section.text) and cue.search(source.text) for claim, cue in _RHETORICAL_CUES
    ) for source in anchors)


def _section_rejection(section, context, operation, catalog):
    labels = set(section.citation_labels)
    cited = [catalog[label] for label in labels if label in catalog]
    named_slots = _named_slots(section.text, context)
    anchor = section.anchor.strip()
    if operation.action == "general":
        if section.kind not in {"background", "suggestion"} or labels or anchor or named_slots:
            return "general_section_scope"
        return None
    if section.kind == "suggestion" and operation.action not in _CREATIVE_ACTIONS:
        return "suggestion_wrong_operation"
    if (section.kind == "suggestion" and len(operation.slots) == 1
            and re.search(r"\bthe other (?:video|clip|one)\b", section.text, re.I)):
        return "wrong_content_target"
    if (operation.action == "source" and (operation.first_spoken_line or EXACT_WORDING.search(operation.text))
            and section.kind != "observation"):
        return "exact_quote_required"
    if section.kind == "background" or not (operation.retrieves or operation.action in _CREATIVE_ACTIONS):
        return "section_wrong_operation"
    if not named_slots <= set(operation.slots):
        return "wrong_content_target"
    if section.kind != "observation":
        if _PROJECT_NUMBER.search(_SLOT_LABEL.sub("", section.text)):
            return "unverified_number_or_link"
        if _PROJECT_OUTCOME.search(section.text):
            return "unsupported_outcome"
    if section.kind == "suggestion" and not _PROPOSAL.search(section.text):
        return "unlabeled_proposal"
    if section.kind == "suggestion" and not labels and not anchor:
        if _FACTUAL_ASSERTION.search(section.text):
            return "uncited_project_fact"
        return None  # A scoped proposal can be useful without a verified hook.
    allowed = set(context.get("operation_evidence", {}).get(section.operation, []))
    cited_slots = {source.slot for source in cited}
    if (context["status"] != "ready" or not labels or not labels <= allowed or not labels <= catalog.keys()
            or not named_slots <= cited_slots or any(source.slot not in operation.slots
                    or source.source_type not in TEXT_SOURCES for source in cited)):
        return "citation_scope"
    if section.kind == "observation":
        return None if all(section.text.strip() in source.text for source in cited) else "inexact_quotation"
    if not anchor or not any(anchor in source.text for source in cited):
        return "missing_evidence_anchor"
    if section.kind == "interpretation":
        clauses = re.split(r"[.!?;\n]+|\b(?:but|however|whereas)\b", section.text, flags=re.I)
        if operation.intent == "hook_analysis" and operation.comparative and any(
            _HOOK_RANK.search(clause) and not _RANK_UNCERTAINTY.search(clause) for clause in clauses
        ):
            return "unverified_hook_ranking"
        if _SPOKEN_OPENING.search(section.text) and any(
            not any(c.slot == slot and c.source_type in {"opening", "hook", "transcript"}
                    and c.start_time is not None and c.end_time is not None for c in cited)
            for slot in named_slots or cited_slots
        ):
            return "opening_claim_without_speech"
        if not _supported_interpretation(section, cited, operation, named_slots):
            return "unsupported_interpretation"
    elif _FACTUAL_ASSERTION.search(section.text):
        return "unverified_project_fact_in_suggestion"
    return None


def _accept_example(section, operation, context):
    if not section.example.strip():
        return True
    return (
        section.kind == "suggestion"
        and _named_slots(section.example, context) <= set(operation.slots)
        and not _PROJECT_NUMBER.search(_SLOT_LABEL.sub("", section.example))
        and not _PROJECT_OUTCOME.search(section.example)
        and not _FACTUAL_ASSERTION.search(section.example)
    )


def _validate_sections(answer, base, context, request, catalog):
    reasons = Counter()
    seen = set()
    covered = {}
    for section in answer.sections if isinstance(answer, MultiPartAnswer) else ():
        if not 1 <= section.operation <= len(request.operations):
            reasons["unknown_operation"] += 1
            continue
        op = request.operations[section.operation - 1]
        key = (section.operation, section.kind, section.text.strip())
        if key in seen:
            continue
        reason = _section_rejection(section, context, op, catalog)
        if reason:
            reasons[reason] += 1
        else:
            if not _accept_example(section, op, context):
                reasons["unsupported_creative_example"] += 1
                section = section.model_copy(update={"example": ""})
            if section.kind == "suggestion" and len(op.slots) == 1 and not _named_slots(section.text, context):
                section = section.model_copy(update={"text": f"**Content {op.slots[0][-1]}:** {section.text}"})
            base.sections.append(section)
            seen.add(key)
            if section.kind == "suggestion" and not section.citation_labels:
                covered.setdefault(section.operation, set()).update(op.slots)
            else:
                covered.setdefault(section.operation, set()).update(catalog[label].slot for label in section.citation_labels)
    accepted = len(base.sections)
    preserve_multi_part_evidence(base, context, request, list(catalog.values()), covered=covered)
    rejected = sum(reasons.values())
    warnings = ["Some generated components did not match the allowed evidence or request scope."] if rejected else []
    outcome = "partial" if accepted and (rejected or base.limitations) else "accepted" if accepted else "fallback"
    return GroundingResult(base, warnings, outcome, accepted, rejected, dict(reasons))


def preserve_multi_part_evidence(answer, context, request, citations, *, covered=None):
    """Keep verified evidence and identify gaps per part when synthesis is incomplete."""
    from app.rag.intelligence_context import evidence_items

    covered = covered or {}
    by_label = {c.citation_label: c for c in citations}
    already_used = {label for section in answer.sections for label in section.citation_labels}
    excerpts = {" ".join(section.text.split()).casefold() for section in answer.sections}
    gaps = {}
    for index, operation in enumerate(request.operations, start=1):
        if operation.action == "general" and index not in covered:
            answer.limitations.append("The general-knowledge part could not be answered in this response.")
        if not operation.retrieves and operation.action not in {"recommend", "suggest"}:
            continue
        missing = set(operation.slots) - covered.get(index, set())
        if not missing:
            continue
        kind = "suggestion" if operation.action in _CREATIVE_ACTIONS else "analysis"
        slots = ", ".join(f"Content {slot[-1]}" for slot in sorted(missing))
        has_sources = any(label in by_label for label in context.get("operation_evidence", {}).get(index, []))
        gaps.setdefault((kind, slots, has_sources), []).append(index)
        if operation.action in _CREATIVE_ACTIONS:
            continue
        # Excerpts are identified as such and do not imply a completed analysis.
        for label in context.get("operation_evidence", {}).get(index, []):
            c = by_label.get(label)
            if c is not None and c.slot in missing and label not in already_used:
                text = c.text[:260].strip()
                key = " ".join(text.split()).casefold()
                if not text or key in excerpts:
                    continue
                section = AnswerSection(
                    operation=index, kind="observation", text=text, citation_labels=[label],
                )
                section._support_only = operation.action != "source" or (
                    not operation.first_spoken_line and not EXACT_WORDING.search(operation.text)
                )
                answer.sections.append(section)
                already_used.add(label)
                excerpts.add(key)
                missing.remove(c.slot)
    for (kind, slots, has_sources), parts in gaps.items():
        part_label = f"part {parts[0]}" if len(parts) == 1 else "parts " + ", ".join(map(str, parts))
        if has_sources:
            answer.limitations.append(f"Could not verify an answer to {part_label} for {slots} ({kind}).")
        else:
            answer.limitations.append(f"Not enough source evidence for {part_label} for {slots} ({kind}).")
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
    by_identity = {citation_identity(item): item for item in answer.evidence}
    answer.evidence = [by_identity[citation_identity(source)] for source in presented]
    return presented

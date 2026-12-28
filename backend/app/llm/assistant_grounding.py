"""Project validated generated components onto current canonical intelligence."""

from collections import Counter
from dataclasses import dataclass, field
import re

from app.llm.grounded_claims import SENTIMENT, sentiment_uncertainty, supported_bound_metric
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
    r"boost(?:ed|s)? (?:retention|engagement|views)|"
    r"audience retention|private analytics|watch time|revenue|conversion rate)\b", re.I,
)
_PROJECT_NUMBER = re.compile(r"(?<!\w)\d+(?:[.,:]\d+)*(?!\w)|https?://|\[[^]]+\]\(", re.I)
_SLOT_LABEL = re.compile(r"\b(?:content|video|clip) ([12])\b", re.I)
_ORDERED_LIST = re.compile(r"(?m)^\s{0,3}\d{1,9}[.)][ \t]+")
_LIST_ITEM = re.compile(r"(?m)^[ \t]{0,3}(?:[-+*]|\d{1,9}[.)])[ \t]+")
_CREATIVE_ACTIONS = {"suggest", "recommend", "rewrite"}
_INTERPRETATION_STOPWORDS = {
    "about", "after", "before", "both", "content", "could", "description", "emphasizes", "first",
    "frames", "introduction", "makes", "opening", "passage", "second", "source", "suggests",
    "their", "there", "these", "they", "this", "transcript", "video", "with", "would",
}
_FACTUAL_ASSERTION = re.compile(
    r"\b(?:says?|said|stated?|claimed?|quoted?|published|reported|recorded|shows? that|"
    r"cures?|prevents?|reduces?|increases?)\b", re.I,
)
_HOOK_RANK = re.compile(r"\b(?:wins?|winner|better|stronger|outperforms?|more effective|superior|more compelling)\b", re.I)
_RANK_UNCERTAINTY = re.compile(
    r"\b(?:cannot|can't|can’t|could not|not enough evidence to|insufficient evidence to|"
    r"no basis to)\s+(?:(?:reliably|definitively)\s+)?(?:determine|establish|verify|say|conclude|decide|tell|rank)\b"
    r"(?!\s+(?:why|how)\b)",
    re.I,
)
_RANK_SCOPE_END = re.compile(r"[,;.!?\n]|\b(?:and|but|however|whereas|while|yet|because|since|so)\b", re.I)
_SPOKEN_OPENING = re.compile(
    r"\b(?:opens?|begins?|starts?) (?:off )?with\b|\b(?:spoken|first) (?:words|line|sentence)\b|"
    r"\b(?:opening|intro(?:duction)?|hook) (?:has|uses|includes|features|asks|says)\b", re.I,
)
_QUOTATION = re.compile(r'"([^"\n]+)"|“([^”\n]+)”')
_SENTENCE_BREAK = re.compile(
    r'(?:(?<=[^\d\s][.!?])|(?<=[.!?]["”])|(?<=(?i:content [12])[.!?]))\s+(?=["“*A-Z])'
    r'|\n[ \t]*\n+|\n(?=[ \t]*(?:[-+*]|\d+[.)])[ \t]+)',
)
_CONTRAST_BREAK = re.compile(r"\s+(?:whereas|while|but)\s+|\s*;\s*", re.I)
_METRIC_COMPARISON = re.compile(
    r"\b(?:more|fewer|less|higher|lower|better|stronger|outperform\w*)\b.{0,55}"
    r"\b(?:views|likes|comments|watch time|retention|engagement|revenue)\b", re.I,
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


def _formatting_free(text):
    return _SLOT_LABEL.sub("", _ORDERED_LIST.sub("", text))


def _claim_rejection(text, sources, operation):
    if _PROJECT_NUMBER.search(_formatting_free(text)):
        return "unverified_number_or_link"
    if (_PROJECT_OUTCOME.search(text) or _METRIC_COMPARISON.search(text) or SENTIMENT.search(text)):
        if not sentiment_uncertainty(text):
            return "unsupported_outcome"
    assertion_text = text
    if operation.intent == "hook_analysis" and operation.comparative and _HOOK_RANK.search(text):
        uncertainty = _RANK_UNCERTAINTY.search(text)
        if uncertainty is None:
            return "unverified_hook_ranking"
        scope_end = _RANK_SCOPE_END.search(text, uncertainty.end())
        if _HOOK_RANK.search(text, 0, uncertainty.start()) or (
            scope_end and _HOOK_RANK.search(text, scope_end.end())
        ):
            return "unverified_hook_ranking"
        # "Cannot definitively say" qualifies our conclusion. Any separate source
        # attribution still needs verification against the original text.
        assertion_text = text[:uncertainty.start()] + " " + text[uncertainty.end():]
    if _SPOKEN_OPENING.search(text) and not any(
        source.source_type in {"opening", "hook", "transcript"}
        and source.start_time is not None and source.end_time is not None for source in sources
    ):
        return "opening_claim_without_speech"
    quotes = [match[1] or match[2] for match in _QUOTATION.finditer(text)]
    if any(not any(quote in source.text for source in sources) for quote in quotes):
        return "inexact_quotation"
    if _FACTUAL_ASSERTION.search(assertion_text):
        if not source_supports(text, sources, operation.text, operation.slots):
            return "unsupported_source_claim"
    return None


def _review_interpretation(section, sources, operation, context):
    """Validate attributions against the source of each clause, then keep supported prose."""
    kept = []
    used = set()
    reasons = Counter()
    recent_slots = set()
    for sentence in _SENTENCE_BREAK.split(section.text):
        clauses = _CONTRAST_BREAK.split(sentence)
        if len(clauses) < 2 or not all(_named_slots(clause, context) for clause in clauses):
            clauses = [sentence]
        reviewed = []
        for clause in clauses:
            named = _named_slots(clause, context)
            if named:
                recent_slots = named
            scoped = [source for source in sources if not recent_slots or source.slot in recent_slots]
            if re.search(r"\bdescription\b", clause, re.I) and not _SPOKEN_OPENING.search(clause):
                scoped = [source for source in scoped if source.source_type == "description"]
            scoped_labels = {source.citation_label for source in scoped}
            reason = _claim_rejection(clause, scoped, operation)
            if not reason and named:
                if not named <= set(operation.slots):
                    reason = "wrong_content_target"
                elif any(not any(source.slot == slot for source in scoped) for slot in named):
                    reason = "citation_scope"
                elif _SPOKEN_OPENING.search(clause) and len(named) > 1 and any(
                    not any(source.slot == slot and source.start_time is not None and source.source_type != "description"
                            for source in scoped) for slot in named
                ):
                    reason = "opening_claim_without_speech"
            if reason:
                reasons[reason] += 1
                continue
            # Topic overlap is a relevance floor, not a phrase or exact-anchor contract.
            # An immediate elaboration can extend a supported claim for the same sources.
            related = any(_topic_words(clause) & _topic_words(source.text) for source in scoped)
            elaboration = bool(used & scoped_labels) and not named
            if not (related or elaboration or scoped and _RANK_UNCERTAINTY.search(clause)):
                reasons["unsupported_interpretation"] += 1
                continue
            reviewed.append(clause)
            used.update(scoped_labels)
        if len(reviewed) == len(clauses):
            kept.append(sentence)
        elif reviewed:
            kept.extend(clause.rstrip(" ,;") + ("" if clause.endswith((".", "?", "!")) else ".")
                        for clause in reviewed)
    if not kept:
        return None, reasons
    text = section.text if not reasons else " ".join(kept)
    return section.model_copy(update={"text": text, "citation_labels": [
        label for label in section.citation_labels if label in used
    ]}), reasons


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
    if section.kind != "interpretation" and not named_slots <= set(operation.slots):
        return "wrong_content_target"
    if section.kind != "observation":
        if section.kind != "interpretation" and _PROJECT_NUMBER.search(_formatting_free(section.text)):
            return "unverified_number_or_link"
        if section.kind != "interpretation" and (
            _PROJECT_OUTCOME.search(section.text) or _METRIC_COMPARISON.search(section.text)
            or SENTIMENT.search(section.text)
        ):
            return "unsupported_outcome"
    if section.kind == "suggestion" and not labels and not anchor:
        if _FACTUAL_ASSERTION.search(section.text):
            return "uncited_project_fact"
        return None  # A scoped proposal can be useful without a verified hook.
    allowed = set(context.get("operation_evidence", {}).get(section.operation, []))
    cited_slots = {source.slot for source in cited}
    if (context["status"] != "ready" or not labels or not labels <= allowed or not labels <= catalog.keys()
            or section.kind != "interpretation" and not named_slots <= cited_slots or any(source.slot not in operation.slots
                    or source.source_type not in TEXT_SOURCES for source in cited)):
        return "citation_scope"
    if section.kind == "observation":
        return None if all(section.text.strip() in source.text for source in cited) else "inexact_quotation"
    if section.kind == "suggestion" and _FACTUAL_ASSERTION.search(section.text):
        return "unverified_project_fact_in_suggestion"
    return None


def _accept_example(section, operation, context):
    if not section.example.strip():
        return True
    return (
        section.kind == "suggestion"
        and _named_slots(section.example, context) <= set(operation.slots)
        and not _PROJECT_NUMBER.search(_formatting_free(section.example))
        and not _PROJECT_OUTCOME.search(section.example)
        and not _METRIC_COMPARISON.search(section.example)
        and not _FACTUAL_ASSERTION.search(section.example)
    )


def _resolve_section_operation(section, request, context, catalog):
    if section.operation is not None:
        return section.operation if section.operation <= len(request.operations) else None
    sources = [catalog[label] for label in section.citation_labels if label in catalog]
    slots = _named_slots(section.text, context) | {source.slot for source in sources}
    allowed = context.get("operation_evidence", {})
    candidates = []
    for index, operation in enumerate(request.operations, 1):
        if section.kind == "background":
            matches = operation.action == "general"
        elif section.kind == "suggestion":
            matches = operation.action in _CREATIVE_ACTIONS or operation.action == "general" and not slots
        else:
            matches = operation.retrieves
        if matches and slots <= set(operation.slots) and all(
            label in allowed.get(index, ()) for label in section.citation_labels
        ):
            candidates.append(index)
    return candidates[0] if len(candidates) == 1 else None


def suggestion_coverage(answer, request):
    delivered = Counter()
    for section in answer.sections:
        if section.kind == "suggestion":
            delivered[section.operation] += max(1, len(_LIST_ITEM.findall(section.text)))
    return [
        {"operation": index, "requested": operation.requested_suggestions, "delivered": delivered[index]}
        for index, operation in enumerate(request.operations, 1) if operation.requested_suggestions
    ]


def _review_suggestion(section, context, operation, catalog):
    starts = [match.start() for match in _LIST_ITEM.finditer(section.text)]
    if len(starts) < 2:
        reason = _section_rejection(section, context, operation, catalog)
        return (None, Counter({reason: 1})) if reason else (section, Counter())
    pieces = [section.text[start:end].strip() for start, end in zip(
        [0, *starts[1:]], [*starts[1:], len(section.text)],
    )]
    kept = []
    reasons = Counter()
    for piece in pieces:
        reason = _section_rejection(section.model_copy(update={"text": piece}), context, operation, catalog)
        if reason:
            reasons[reason] += 1
        else:
            kept.append(piece)
    if not kept:
        return None, reasons
    return section.model_copy(update={"text": "\n".join(kept)}) if reasons else section, reasons


def _validate_sections(answer, base, context, request, catalog):
    reasons = Counter()
    seen = set()
    covered = {}
    for section in answer.sections if isinstance(answer, MultiPartAnswer) else ():
        index = _resolve_section_operation(section, request, context, catalog)
        if index is None:
            reasons["unknown_operation"] += 1
            continue
        section = section.model_copy(update={"operation": index})
        op = request.operations[index - 1]
        key = (section.operation, section.kind, section.text.strip())
        if key in seen:
            continue
        if section.kind == "suggestion":
            section, failures = _review_suggestion(section, context, op, catalog)
            reasons.update(failures)
            if section is None:
                continue
        else:
            reason = _section_rejection(section, context, op, catalog)
            if reason:
                reasons[reason] += 1
                continue
        if section.kind == "interpretation":
            section, failures = _review_interpretation(
                section, [catalog[label] for label in section.citation_labels], op, context,
            )
            reasons.update(failures)
            if section is None:
                continue
        if not _accept_example(section, op, context):
            reasons["unsupported_creative_example"] += 1
            section = section.model_copy(update={"example": ""})
        if section.kind == "suggestion" and len(op.slots) == 1 and not _named_slots(section.text, context):
            separator = "\n\n" if _LIST_ITEM.match(section.text) else " "
            section = section.model_copy(update={"text": f"**Content {op.slots[0][-1]}:**{separator}{section.text}"})
        base.sections.append(section)
        seen.add(key)
        if section.kind == "suggestion" and not section.citation_labels:
            covered.setdefault(index, set()).update(op.slots)
        else:
            covered.setdefault(index, set()).update(catalog[label].slot for label in section.citation_labels)
    accepted = len(base.sections)
    preserve_multi_part_evidence(base, context, request, list(catalog.values()), covered=covered)
    incomplete = [row for row in suggestion_coverage(base, request)
                  if 0 < row["delivered"] < row["requested"]]
    for row in incomplete:
        base.limitations.append(
            f"I could give {row['delivered']} of the {row['requested']} requested suggestions for part {row['operation']}."
        )
    rejected = sum(reasons.values())
    warnings = ["Some generated components did not match the allowed evidence or request scope."] if rejected else []
    if incomplete:
        warnings.append("A requested set of suggestions was incomplete.")
    if accepted and any(section._evidence_fallback for section in base.sections):
        warnings.append("Verified source observations were used for a missing analytical component.")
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
        if operation.comparative and context["status"] == "ready" and operation.action in {"analysis", "source"}:
            exact = operation.action == "source" and (operation.first_spoken_line or EXACT_WORDING.search(operation.text))
            sources = [by_label[label] for label in context.get("operation_evidence", {}).get(index, [])
                       if label in by_label]
            summary = None if exact else _comparison_fallback(
                index, sources, missing, opening=operation.intent == "hook_analysis", lead=not covered.get(index),
            )
            if summary is not None:
                position = next((position for position, section in enumerate(answer.sections)
                                 if section.operation > index), len(answer.sections))
                answer.sections.insert(position, summary)
                already_used.update(summary.citation_labels)
                continue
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


def _comparison_fallback(index, sources, missing, *, opening, lead):
    """Explain which source facts can still support a comparison."""
    lines = []
    labels = []
    for slot in sorted(missing):
        candidates = [source for source in sources if source.slot == slot]
        spoken = next((source for source in candidates if source.source_type in {"opening", "hook", "transcript"}
                       and source.start_time is not None and source.end_time is not None), None)
        source = spoken or next((source for source in candidates if source.source_type == "description"), None)
        if source is None:
            continue
        wording = " ".join(source.text.split())
        excerpt = re.sub(r"([\\`*_{}\[\]<>~|])", r"\\\1", wording[:144])
        if len(wording) > 144:
            excerpt += "…"
        scope = ("verified opening speech" if opening else "verified spoken passage") if spoken else "description framing"
        lines.append(f"**Content {slot[-1]} — {scope}:** “{excerpt}”")
        labels.append(source.citation_label)
    if not lines:
        return None
    if lead:
        if opening:
            lines.insert(0, "The available evidence does not establish which hook is better. Here is what can be compared.")
        else:
            lines.insert(0, "The evidence supports these source observations about how the videos present their topics.")
    section = AnswerSection(operation=index, kind="interpretation", text="\n\n".join(lines), citation_labels=labels)
    section._evidence_fallback = True
    return section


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

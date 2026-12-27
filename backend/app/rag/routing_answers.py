"""Project resolved operations into existing response types using canonical values."""

import re
from dataclasses import replace

from app.insights.observed_intelligence import compare_reported_counts
from app.llm.structured_outputs import ComparisonAnswer, ExplanationPoint, MetricAnswer, MetricItem, MultiPartAnswer, RecommendationAnswer
from app.rag.query_router import DESCRIPTIVE_GAP, QUOTED, ResolvedRequest, parse_target_reference_slots


_VALUE_KEYS = {"subscriber_count": "subscribers", "follower_count": "followers"}
_REPORTED_COUNTS = {"likes", "comments", "reactions", "shares", "subscribers", "followers"}
_DECISIONS = {"views": "reach", "like_rate": "like_rate", "comment_rate": "comment_rate", "audience_efficiency": "audience_efficiency"}


def multi_part_answer(context, plan, citations):
    from app.rag.intelligence_context import evidence_items

    answer = MultiPartAnswer(objective=context["selected_objective"], limitations=[
        op.limitation for op in plan.operations if op.limitation
    ])
    if context["status"] != "ready":
        if any(op.action != "general" for op in plan.operations):
            answer.limitations.extend(context.get("limitations", []))
        return answer
    data = context["summary"].get("intelligence") or {"contents": []}
    used = set()
    for op in plan.operations:
        if op.action == "metric_comparison" and op.fields:
            for field in op.fields:
                if field not in _DECISIONS and _VALUE_KEYS.get(field, field) not in _REPORTED_COUNTS:
                    continue
                fact = _comparison_answer(context, data, replace(op, fields=(field,)), [], [])
                # Keep the verified decision and its caveats. Display values once in the table.
                fact.key_reasons = [fact.key_reasons[0], *fact.key_reasons[3:]]
                answer.facts.append(fact)
            fields = tuple(dict.fromkeys((*op.fields, *(("likes", "comments") if "like_rate" in op.fields else ()))))
            metrics = _metric_items(data, replace(op, fields=fields), citations)
        elif op.action in {"metric", "availability", "overview", "metric_comparison"}:
            scoped = [c for c in citations if c.slot in op.slots and c.score is None]
            if context["summary"].get("intelligence"):
                fact = routed_answer(context, ResolvedRequest((op,)), scoped)
            else:
                # A legacy snapshot has no current scoped public-fact representation.
                # Keep its available citations without inferring missing values.
                fact = MetricAnswer(summary="Current structured facts are unavailable for this comparison.",
                                    evidence=evidence_items(scoped))
            used.update(item.citation_label for item in fact.evidence)
            fact.evidence = []
            answer.facts.append(fact)
            continue
        elif op.action == "performance" and op.fields:
            metrics = _metric_items(data, op, citations)
        else:
            continue
        used.update(metric.citation_label for metric in metrics if metric.citation_label)
        answer.facts.append(MetricAnswer(summary="Public values from the current snapshot.", metrics=metrics))
    answer.evidence = evidence_items([c for c in citations if c.citation_label in used])
    if answer.facts:
        answer.creators = {item["slot"]: item["creator"] for item in data["contents"] if item.get("creator")}
    if plan.generates:
        answer.limitations.extend(context.get("limitations", []))
    return answer


def routed_answer(context, plan: ResolvedRequest, citations):
    from app.rag.intelligence_context import evidence_items, recommendation_items
    from app.rag.observed_context import observed_answer

    data = context["summary"]["intelligence"]
    objective = context["selected_objective"]
    limitations = list(context.get("limitations", []))
    analytical = plan.analytical
    evidence = evidence_items(citations)
    constraints = [op.limitation for op in plan.operations if op.limitation]
    metric = next((op for op in plan.operations if op.action == "metric"), None)
    comparison = next((op for op in plan.operations if op.action == "metric_comparison"), None)
    recommendation = next((op for op in plan.operations if op.action in {"recommend", "rewrite"}), None)
    availability = next((op for op in plan.operations if op.action == "availability"), None)
    limitations.extend(constraints)
    if analytical and context.get("scoped_evidence_insufficient"):
        limitations.append("The available passages do not provide enough source evidence to answer the analytical part.")

    if comparison and not comparison.fields:
        answer = observed_answer(context, comparison.text, comparison.intent, citations, operation=comparison)
        return answer.model_copy(update={"limitations": list(dict.fromkeys([*answer.limitations, *limitations]))})
    if comparison:
        return _comparison_answer(context, data, comparison, evidence, limitations)
    if metric:
        metrics = _metric_items(data, metric, citations)
        return MetricAnswer(
            summary="Requested public values from the current snapshot.",
            objective=objective, evidence_status="source_observations", metrics=metrics,
            evidence=evidence, limitations=limitations,
        )
    if recommendation:
        recommendations = recommendation_items(context, recommendation.text, citations, operation=recommendation)
        return RecommendationAnswer(
            summary=("Supported wording experiments from current evidence." if recommendations
                     else "The available findings do not support a specific wording change."),
            objective=objective, evidence_status="supported" if recommendations else "source_observations",
            recommendations=recommendations, evidence=evidence, limitations=limitations,
        )
    if availability:
        fields = _metric_items(data, availability, citations)
        source_kinds = availability.text.casefold()
        notes = []
        for slot in availability.slots:
            source = context.get("content_evidence", {}).get(slot, {})
            label = f"Content {slot[-1]}"
            if "transcript" in source_kinds or "caption" in source_kinds:
                quality = source.get("quality", {}).get("status", "unavailable")
                status = "text available; timestamps unavailable" if quality == "not_assessable" else quality.replace("_", " ")
                notes.append(f"{label} transcript evidence status: {status}.")
            elif "description" in source_kinds:
                notes.append(f"{label} description: {'available' if source.get('description') else 'unavailable'}.")
            elif not fields:
                item = next((row for row in data["contents"] if row["slot"] == slot), {})
                absent = [key for key in ("views", "likes", "comments") if item.get("values", {}).get(key) is None]
                notes.append(f"{label}: " + (f"unavailable public fields: {', '.join(absent)}." if absent else "Views, likes and comments are available."))
        return MetricAnswer(summary=" ".join(notes) or "Availability of the requested public metrics.",
                            objective=objective, metrics=fields, evidence_status="source_observations",
                            evidence=evidence, limitations=limitations)
    operation = plan.primary
    if operation.intent in {"hook_analysis", "insight_summary"} or operation.action == "performance" and operation.comparative:
        answer = observed_answer(context, operation.text, operation.intent, citations, operation=operation)
        notes = list(dict.fromkeys([*answer.limitations, *limitations]))
        if operation.intent == "hook_analysis" and context.get("scoped_evidence_insufficient"):
            return RecommendationAnswer(
                summary=" ".join(answer.key_reasons), objective=objective,
                evidence_status="insufficient_evidence", evidence=evidence, limitations=notes,
            )
        return answer.model_copy(update={"limitations": notes})
    return RecommendationAnswer(
        summary=("Source-supported interpretation of the requested passage."
                 if not context.get("scoped_evidence_insufficient") else "I could not find enough source evidence for this question."),
        objective=objective, evidence_status="source_observations", evidence=evidence, limitations=limitations,
    )


def _metric_items(data, operation, citations):
    metrics = []
    by_slot = {item["slot"]: item for item in data["contents"]}
    for slot in operation.slots:
        item = by_slot.get(slot, {})
        label = next((c.citation_label for c in citations if c.slot == slot and c.source_type == "metadata"), None)
        for field in operation.fields:
            key = _VALUE_KEYS.get(field, field)
            value = item.get("values", {}).get(key, item.get(key))
            available = value is not None and label is not None
            metrics.append(MetricItem(name=field, slot=slot, value=value if available else None,
                                      availability="confirmed" if available else "unavailable",
                                      citation_label=label if available else None))
    return metrics


def _comparison_answer(context, data, operation, evidence, limitations):
    decision = context["summary"]["goal_comparison"]
    field = operation.fields[0] if len(operation.fields) == 1 else None
    reported = _VALUE_KEYS.get(field, field)
    if field in _DECISIONS:
        decision = data["decisions"][_DECISIONS[field]]
    elif reported in _REPORTED_COUNTS:
        decision = compare_reported_counts(data["contents"], reported)
    reasons = [decision["explanation"]]
    if field:
        for slot, value in decision["values"].items():
            reasons.append(f"Content {slot[-1]} {field.replace('_', ' ')}: {value if value is not None else 'Unavailable'}.")
    if field in _DECISIONS or reported in _REPORTED_COUNTS:
        if gap := _descriptive_gap(operation, decision):
            reasons.append(gap)
    return ComparisonAnswer(
        winner=decision["outcome"] if decision["outcome"] in {"content_1", "content_2", "tie"} else "insufficient_evidence",
        confidence=0, objective={"views": "reach", "like_rate": "engagement"}.get(field, field), decision_status=decision["outcome"],
        evidence_status=decision.get("status") or decision["eligibility"]["status"],
        canonical_decision=decision, key_reasons=reasons, evidence=evidence,
        limitations=list(dict.fromkeys([*decision["limitations"], *limitations])),
    )


def _descriptive_gap(operation, decision):
    text = QUOTED.sub(" ", operation.text.casefold())
    if decision["status"] not in {"eligible", "descriptive"} or not DESCRIPTIVE_GAP.search(text):
        return None
    difference = decision["difference"]
    if difference is None:
        return None
    if re.search(r"\bpercentage points?\b", text):
        if decision["units"] != "percent":
            return "Percentage points apply to rates expressed as percentages."
        return f"The observed gap is {abs(difference):.6g} percentage points."
    if re.search(r"\b(?:relativ\w+|percent(?:age)?)\b", text):
        baseline_phrase = re.search(r"\b(?:relative to|compared (?:to|with)|than)\s+(.+)$", text)
        baseline_slot = parse_target_reference_slots(baseline_phrase[1])[0] if baseline_phrase else None
        if not baseline_slot:
            return "Specify a baseline video to calculate a relative percentage difference."
        baseline = decision["values"][baseline_slot]
        if not baseline:
            return "A relative percentage difference requires a nonzero baseline."
        target = next(slot for slot in decision["values"] if slot != baseline_slot)
        relative = 100 * (decision["values"][target] - baseline) / baseline
        return f"Content {target[-1]}'s observed value is {relative:+.6g}% relative to Content {baseline_slot[-1]}."
    unit = "percentage points" if decision["units"] == "percent" else decision["units"].replace("_", " ")
    return f"The observed gap is {abs(difference):.6g} {unit}."


def preserve_mixed_excerpt(answer, plan, citations):
    """Preserve scoped evidence if the single generation yields no usable explanation."""
    if isinstance(answer, MultiPartAnswer) or not plan or len(plan.operations) < 2 or not plan.analytical or answer.explanation:
        return answer
    operation = plan.analytical
    usable = [
        c for c in citations if c.slot in operation.slots
        and (c.score is not None or operation.intent == "hook_analysis" and c.source_type == "opening")
        and c.source_type in {"opening", "hook", "transcript", "description"}
        and (not operation.source_type or c.source_type == operation.source_type)
    ]
    if not usable:
        return answer
    seen = set()
    points = []
    for citation in usable:
        if citation.slot in seen:
            continue
        seen.add(citation.slot)
        points.append(ExplanationPoint(
            text=f'Content {citation.slot[-1]} source excerpt: "{citation.text[:260].strip()}"',
            citation_labels=[citation.citation_label],
        ))
    return answer.model_copy(update={
        "explanation": points,
        "limitations": list(dict.fromkeys([*answer.limitations, "The analytical component is shown as a source excerpt."])),
    })


def analytical_source_limitations(context, operation, supported_slots, citations):
    """Distinguish unavailable sources from passages that did not establish an answer."""
    from app.llm.source_claims import TEXT_SOURCES

    visible = {source.slot for source in citations if source.source_type in TEXT_SOURCES
               and (not operation.source_type or source.source_type == operation.source_type)}
    notes = []
    for slot in sorted(set(operation.slots) - supported_slots):
        label = f"Content {slot[-1]}"
        availability = context.get("content_evidence", {}).get(slot, {})
        if slot in visible:
            notes.append(f"The presented passages did not verify the requested conclusion for {label}.")
        elif operation.source_type == "description":
            notes.append(f"{label} has a description, but no supporting passage was presented."
                         if availability.get("description") else f"{label} has no available description.")
        elif (availability.get("quality") or {}).get("status") in {"valid", "partial", "not_assessable"}:
            notes.append(f"{label} has transcript evidence, but no supporting passage was presented.")
        elif availability.get("description") and not operation.source_type:
            notes.append(f"{label} has a description, but no supporting passage was presented.")
        else:
            notes.append(f"No usable transcript was available for {label}.")
    return notes

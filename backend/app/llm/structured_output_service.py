import json
import re
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from app.llm.citation_service import validate_evidence_items
from app.llm.structured_outputs import (
    ComparisonAnswer,
    EvidenceItem,
    MetricAnswer,
    MetricItem,
    MultiPartAnswer,
    RecommendationAnswer,
    StructuredAnswer,
    StructuredAnswerType,
    answer_has_factual_claims,
)
from app.models.chat import Citation


class StructuredOutputParseResult(BaseModel):
    answer: StructuredAnswer
    used_fallback: bool = False
    warnings: list[str] = Field(default_factory=list)
    grounding_outcome: str | None = None
    accepted_components: int = 0
    rejected_components: int = 0
    rejection_reasons: dict[str, int] = Field(default_factory=dict)


def parse_structured_output(
    raw_output: str,
    answer_type: StructuredAnswerType | str,
    *,
    citations: Sequence[Citation] | None = None,
    canonical_context: dict | None = None,
    question: str = "",
    intent: str = "general",
    resolved_request=None,
) -> StructuredOutputParseResult:
    normalized_type = StructuredAnswerType(answer_type)

    try:
        payload = _extract_json_object(raw_output)
        payload.setdefault("answer_type", normalized_type.value)
        answer = structured_answer_schema(normalized_type).model_validate(payload)
    except (ValueError, TypeError, json.JSONDecodeError, ValidationError):
        warning = (
            "The model response could not be validated, so a safe "
            "insufficient-evidence response was returned."
        )
        return fallback_structured_answer(
            normalized_type, "Generated JSON was invalid; the current canonical answer was retained." if canonical_context is not None else warning,
            citations=citations, canonical_context=canonical_context, question=question, intent=intent,
            resolved_request=resolved_request,
        )
    return validate_structured_answer(
        answer, citations=citations, canonical_context=canonical_context, question=question,
        intent=intent, resolved_request=resolved_request,
    )


def fallback_structured_answer(
    answer_type: StructuredAnswerType,
    warning: str,
    *,
    citations: Sequence[Citation] | None = None,
    canonical_context: dict | None = None,
    question: str = "",
    intent: str = "general",
    resolved_request=None,
) -> StructuredOutputParseResult:
    if canonical_context is not None:
        from app.rag.intelligence_context import canonical_answer
        presented = list(citations or [])
        answer = canonical_answer(canonical_context, question, intent, presented, request=resolved_request)
        if isinstance(answer, MultiPartAnswer):
            from app.llm.assistant_grounding import preserve_multi_part_evidence

            preserve_multi_part_evidence(answer, canonical_context, resolved_request, presented)
            answer.limitations.append(warning)
        elif canonical_context["status"] == "ready" and resolved_request and resolved_request.analytical:
            from app.llm.assistant_grounding import mark_analytical_insufficiency

            mark_analytical_insufficiency(answer, canonical_context, resolved_request.analytical, presented)
    else:
        answer = _fallback_answer(answer_type, warning)
    return StructuredOutputParseResult(answer=answer, used_fallback=True, warnings=[warning])


def validate_structured_answer(
    answer: StructuredAnswer,
    *,
    citations: Sequence[Citation] | None = None,
    canonical_context: dict | None = None,
    question: str = "",
    intent: str = "general",
    resolved_request=None,
) -> StructuredOutputParseResult:
    if canonical_context is not None:
        from app.llm.assistant_grounding import validate_generated_answer
        result = validate_generated_answer(
            answer, canonical_context, question, intent, list(citations or []), request=resolved_request,
        )
        return StructuredOutputParseResult(
            answer=result.answer, used_fallback=result.outcome == "fallback", warnings=result.warnings,
            grounding_outcome=result.outcome, accepted_components=result.accepted_components,
            rejected_components=result.rejected_components,
            rejection_reasons=result.rejection_reasons,
        )
    if citations is None:
        return StructuredOutputParseResult(answer=answer)

    validation = validate_evidence_items(
        answer.evidence,
        citations,
        factual_claims_present=answer_has_factual_claims(answer),
    )
    answer = _apply_citation_validation(
        answer,
        grounded_evidence=validation.evidence,
        valid_citation_labels={item.citation_label for item in validation.evidence},
        warnings=validation.warnings,
    )
    return StructuredOutputParseResult(
        answer=answer,
        used_fallback=False,
        warnings=validation.warnings,
    )


def structured_answer_json_schema(
    answer_type: StructuredAnswerType | str,
) -> dict[str, Any]:
    return structured_answer_schema(StructuredAnswerType(answer_type)).model_json_schema()


def render_structured_answer(answer: StructuredAnswer) -> str:
    if isinstance(answer, MultiPartAnswer):
        return _render_multi_part(answer)
    if isinstance(answer, MetricAnswer):
        lines = [answer.summary]
        if answer.metrics:
            lines.extend(["", "## Confirmed metrics"])
            for metric in answer.metrics:
                slot = _slot_label(metric.slot)
                value = metric.value if metric.availability == "confirmed" else "Unavailable"
                lines.append(f"- **{slot} {metric.name}:** {value}")
    elif isinstance(answer, ComparisonAnswer):
        lines = [
            f"## Verdict\n{_winner_label(answer.winner)}",
            f"**Objective:** {answer.objective or 'not specified'}; **Evidence status:** {answer.evidence_status}",
        ]
        reasons = [reason for reason in answer.key_reasons if reason.strip()]
        if reasons:
            lines.extend(["", "## Key reasons"])
            lines.extend(
                f"{index}. {reason}"
                for index, reason in enumerate(reasons, start=1)
            )
        if answer.recommendations:
            lines.extend(["", "## Recommendations"])
            lines.extend(_recommendation_lines(answer.recommendations))
    else:
        lines = [answer.summary]
        if answer.recommendations:
            lines.extend(["", "## Recommendations"])
            lines.extend(_recommendation_lines(answer.recommendations))

    if answer.explanation:
        explanation=['## Explanation']
        explanation.extend('- '+point.text+' ['+'; '.join(point.citation_labels)+']' for point in answer.explanation)
        lines=explanation+['']+lines
    if isinstance(answer, RecommendationAnswer) and answer.hypothetical_draft:
        lines.extend(["", "## Hypothetical draft (not a measured improvement)", answer.hypothetical_draft.text])
    limitations = [limitation for limitation in answer.limitations if limitation.strip()]
    if limitations:
        lines.extend(["", "## Limitations"])
        lines.extend(f"- {limitation}" for limitation in limitations)

    return "\n".join(lines).strip()


def _render_multi_part(answer: MultiPartAnswer) -> str:
    lines = []
    metrics = {}
    comparisons = []
    for fact in answer.facts:
        if isinstance(fact, MetricAnswer) and fact.metrics:
            for metric in fact.metrics:
                metrics.setdefault(metric.name, {})[metric.slot] = metric
        elif isinstance(fact, ComparisonAnswer) and fact.canonical_decision:
            comparisons.extend(fact.key_reasons)
        else:
            lines.append(render_structured_answer(fact))
    if metrics:
        slots = [slot for slot in ("content_1", "content_2") if any(slot in row for row in metrics.values())]
        labels = [_table_cell(answer.creators.get(slot, _slot_label(slot))) for slot in slots]
        lines.extend(["## Verified public metrics", "| Metric | " + " | ".join(labels) + " |",
                      "| " + " | ".join(["---"] * (len(slots) + 1)) + " |"])
        for name, row in metrics.items():
            cells = [_format_metric(row[slot]) if slot in row else "—" for slot in slots]
            lines.append("| " + name.replace("_", " ").capitalize() + " | " + " | ".join(cells) + " |")
        lines.append("")
    lines.extend(dict.fromkeys(comparisons))
    reference_numbers = {item.citation_label: index for index, item in enumerate(answer.evidence, 1)}
    headings = {"interpretation": "Interpretation", "suggestion": "Suggested actions",
                "background": "General background", "observation": "Verified source excerpts"}
    sections = [section for section in answer.sections if not section._support_only]
    mixed = len({section.kind for section in sections}) > 1
    previous_kind = None
    for section in sections:
        kind = section.kind
        if kind != previous_kind and (kind in {"observation", "interpretation", "suggestion"} and not section._evidence_fallback
                                      or mixed and previous_kind):
            lines.extend(["", f"## {headings[kind]}"])
        previous_kind = kind
        text = section.text.strip()
        if kind == "observation":
            text = "> " + text.replace("\n", "\n> ")
        references = " ".join(f"[{reference_numbers[label]}]" for label in section.citation_labels
                              if label in reference_numbers and kind != "suggestion")
        lines.extend(["", f"{text} {references}" if references else text])
        if kind == "suggestion" and section.example.strip():
            lines.extend(["", "**Example wording**", "", section.example.strip()])
    limitations = list(dict.fromkeys(note.strip() for note in
                                    [*answer.limitations, *[note for fact in answer.facts for note in fact.limitations]]
                                    if note.strip()))
    if limitations:
        lines.extend(["", "## What the evidence supports", *[f"- {note}" for note in limitations]])
    return "\n".join(lines).strip() or "The requested information could not be verified."


def _format_metric(metric: MetricItem) -> str:
    value = metric.value
    if metric.availability != "confirmed":
        return "Unavailable"
    if isinstance(value, (int, float)):
        return f"{value:.2f}%" if "rate" in metric.name and metric.name != "audience_efficiency" else f"{value:,}"
    return _table_cell(str(value))


def _table_cell(text: str) -> str:
    return text.replace("\\", r"\\").replace("|", r"\|").replace("\r", " ").replace("\n", " ")



def _recommendation_lines(items) -> list[str]:
    lines=[]
    for index,item in enumerate(items,start=1):
        target=(_slot_label(item.target_slot)+": ") if item.target_slot else ""
        lines.append(f"{index}. **{target}{item.recommendation}** ({item.priority} priority) - {item.rationale}")
        if item.experiment:lines.append("   - Experiment: "+item.experiment)
        if item.limitation:lines.append("   - Limitation: "+item.limitation)
    return lines


def _extract_json_object(raw_output: str) -> dict[str, Any]:
    value = raw_output.strip()
    if not value:
        raise ValueError("Model output is empty.")

    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", value, re.DOTALL | re.IGNORECASE)
    if fenced:
        value = fenced.group(1)

    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        start = value.find("{")
        end = value.rfind("}")
        if start < 0 or end <= start:
            raise
        parsed = json.loads(value[start : end + 1])

    if not isinstance(parsed, dict):
        raise TypeError("Structured output must be a JSON object.")
    return parsed


def structured_answer_schema(answer_type: StructuredAnswerType) -> type[BaseModel]:
    return {
        StructuredAnswerType.METRIC: MetricAnswer,
        StructuredAnswerType.COMPARISON: ComparisonAnswer,
        StructuredAnswerType.RECOMMENDATION: RecommendationAnswer,
        StructuredAnswerType.MULTI_PART: MultiPartAnswer,
    }[answer_type]


def _fallback_answer(
    answer_type: StructuredAnswerType,
    warning: str,
) -> StructuredAnswer:
    if answer_type == StructuredAnswerType.MULTI_PART:
        return MultiPartAnswer(limitations=[warning])
    if answer_type == StructuredAnswerType.METRIC:
        return MetricAnswer(
            summary="Confirmed metric evidence is unavailable.",
            limitations=[warning],
        )
    if answer_type == StructuredAnswerType.COMPARISON:
        return ComparisonAnswer(
            winner="insufficient_evidence",
            confidence=0.0,
            limitations=[warning],
        )
    return RecommendationAnswer(
        summary="Evidence-backed recommendations are unavailable.",
        limitations=[warning],
    )


def _apply_citation_validation(
    answer: StructuredAnswer,
    *,
    grounded_evidence: list[EvidenceItem],
    valid_citation_labels: set[str],
    warnings: list[str],
) -> StructuredAnswer:
    limitations = list(dict.fromkeys([*answer.limitations, *warnings]))

    if isinstance(answer, MetricAnswer):
        metrics = [
            metric
            if metric.availability == "unavailable"
            or metric.citation_label in valid_citation_labels
            else MetricItem(
                name=metric.name,
                slot=metric.slot,
                availability="unavailable",
            )
            for metric in answer.metrics
        ]
        return answer.model_copy(
            update={
                "metrics": metrics,
                "evidence": grounded_evidence,
                "limitations": limitations,
            }
        )

    if isinstance(answer, ComparisonAnswer) and answer_has_factual_claims(answer) and not grounded_evidence:
        return answer.model_copy(
            update={
                "winner": "insufficient_evidence",
                "confidence": 0.0,
                "key_reasons": [],
                "evidence": [],
                "limitations": limitations,
            }
        )

    recommendations = [
        item.model_copy(
            update={
                "citation_labels": [
                    label
                    for label in item.citation_labels
                    if label in valid_citation_labels
                ]
            }
        )
        for item in answer.recommendations
    ]

    return answer.model_copy(
        update={
            "evidence": grounded_evidence,
            "limitations": limitations,
            "recommendations": recommendations,
        }
    )


def _slot_label(slot: str) -> str:
    return "Content 1" if slot == "content_1" else "Content 2"


def _winner_label(winner: str) -> str:
    return {
        "content_1": "Content 1 has the stronger supported result.",
        "content_2": "Content 2 has the stronger supported result.",
        "tie": "The available evidence supports a tie.",
        "insufficient_evidence": "There is insufficient evidence to name a winner.",
    }[winner]


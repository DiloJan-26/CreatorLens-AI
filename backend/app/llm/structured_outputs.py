import re
from enum import StrEnum
from typing import Annotated, Literal, TypeAlias

from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator


ContentSlot: TypeAlias = Literal["content_1", "content_2"]


class StructuredAnswerType(StrEnum):
    METRIC = "metric"
    COMPARISON = "comparison"
    RECOMMENDATION = "recommendation"
    MULTI_PART = "multi_part"


class EvidenceItem(BaseModel):
    project_id: str | None = None
    content_id: str | None = None
    evidence_id: str | None = None
    evidence_revision: str | None = None
    start_time: float | None = None
    end_time: float | None = None
    claim_type: Literal["observation", "derived_fact", "interpretation", "hypothesis", "not_assessable"] = "interpretation"
    citation_label: str = Field(min_length=1)
    claim: str = Field(min_length=1)
    slot: ContentSlot | None = None
    platform: str | None = None
    source_type: str | None = None
    excerpt: str | None = None


class MetricItem(BaseModel):
    name: str = Field(min_length=1)
    slot: ContentSlot
    value: str | int | float | None = None
    availability: Literal["confirmed", "unavailable"]
    citation_label: str | None = None

    @model_validator(mode="after")
    def validate_availability(self) -> "MetricItem":
        if self.availability == "confirmed":
            if self.value is None:
                raise ValueError("Confirmed metrics require a value.")
            if not (self.citation_label or "").strip():
                raise ValueError("Confirmed metrics require a citation label.")
        elif self.value is not None or self.citation_label is not None:
            raise ValueError(
                "Unavailable metrics cannot contain a value or citation label."
            )
        return self


class RecommendationItem(BaseModel):
    recommendation_id: str | None = None
    target_content_id: str | None = None
    target_slot: ContentSlot | None = None
    objective: str | None = None
    experiment: str | None = None
    limitation: str | None = None
    source_evidence_ids: list[str] = Field(default_factory=list)
    recommendation: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    priority: Literal["high", "medium", "low"] = "medium"
    citation_labels: list[str] = Field(default_factory=list)


class ExplanationPoint(BaseModel):
    """A bounded, source-linked interpretation, separate from authoritative decisions."""
    text: str = Field(min_length=1, max_length=600)
    citation_labels: list[str] = Field(min_length=1, max_length=4)


class MetricAnswer(BaseModel):
    explanation: list[ExplanationPoint] = Field(default_factory=list, max_length=4)
    objective: str | None = None
    evidence_status: str = "legacy_unverified"
    answer_type: Literal["metric"] = "metric"
    summary: str = Field(min_length=1)
    metrics: list[MetricItem] = Field(default_factory=list)
    evidence: list[EvidenceItem] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class ComparisonAnswer(BaseModel):
    explanation: list[ExplanationPoint] = Field(default_factory=list, max_length=4)
    objective: str | None = None
    decision_status: str | None = None
    evidence_status: str = "legacy_unverified"
    confidence_status: str = "uncalibrated_compatibility_only"
    canonical_decision: dict | None = None
    answer_type: Literal["comparison"] = "comparison"
    winner: Literal[
        "content_1",
        "content_2",
        "tie",
        "insufficient_evidence",
    ]
    confidence: float = Field(ge=0.0, le=1.0)
    key_reasons: list[str] = Field(default_factory=list)
    evidence: list[EvidenceItem] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    recommendations: list[RecommendationItem] = Field(default_factory=list)


class HypotheticalDraft(BaseModel):
    target_content_id: str
    recommendation_id: str
    source_evidence_ids: list[str] = Field(min_length=1)
    text: str = Field(min_length=1, max_length=700)
    status: Literal["hypothesis"] = "hypothesis"


class RecommendationAnswer(BaseModel):
    explanation: list[ExplanationPoint] = Field(default_factory=list, max_length=4)
    hypothetical_draft: HypotheticalDraft | None = None
    objective: str | None = None
    evidence_status: str = "legacy_unverified"
    answer_type: Literal["recommendation"] = "recommendation"
    summary: str = Field(min_length=1)
    recommendations: list[RecommendationItem] = Field(default_factory=list)
    evidence: list[EvidenceItem] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class AnswerSection(BaseModel):
    _support_only: bool = PrivateAttr(default=False)
    _evidence_fallback: bool = PrivateAttr(default=False)
    operation: int | None = Field(default=None, ge=1)
    kind: Literal["observation", "interpretation", "suggestion", "background"]
    text: str = Field(min_length=1)
    anchor: str = ""  # Accept historical envelopes. The current provider contract uses citation labels.
    example: str = Field(default="", max_length=1200, description="Original proposed wording for a suggestion.")
    citation_labels: list[str] = Field(default_factory=list)

    @field_validator("text")
    @classmethod
    def meaningful_text(cls, value: str) -> str:
        # Leave Markdown intact. Renderers omit empty list nodes, including in saved turns.
        if not value.strip() or not re.search(r"\w", value):
            raise ValueError("Empty answer section.")
        return value.strip()


class MultiPartAnswer(BaseModel):
    answer_type: Literal["multi_part"] = "multi_part"
    objective: str | None = None
    sections: list[AnswerSection] = Field(default_factory=list)
    facts: list[MetricAnswer | ComparisonAnswer | RecommendationAnswer] = Field(default_factory=list)
    creators: dict[str, str] = Field(default_factory=dict)
    evidence: list[EvidenceItem] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


StructuredAnswer: TypeAlias = Annotated[
    MetricAnswer | ComparisonAnswer | RecommendationAnswer | MultiPartAnswer,
    Field(discriminator="answer_type"),
]


def answer_has_factual_claims(answer: StructuredAnswer) -> bool:
    if isinstance(answer, MultiPartAnswer):
        return any(answer_has_factual_claims(fact) for fact in answer.facts)
    if isinstance(answer, MetricAnswer):
        return any(metric.availability == "confirmed" for metric in answer.metrics)
    if isinstance(answer, ComparisonAnswer):
        return answer.winner != "insufficient_evidence" or bool(answer.key_reasons)
    return bool(answer.recommendations)


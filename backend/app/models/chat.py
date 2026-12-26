from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, PrivateAttr
from app.insights.comparison_models import ComparisonObjective


ChatRole = Literal["user", "assistant", "system"]
QuestionIntent = Literal[
    "metrics",
    "creator_info",
    "insight_summary",
    "hook_analysis",
    "content_summary",
    "performance_reasoning",
    "improvement_suggestions",
    "rewrite_request",
    "metadata_missing",
    "general",
]


class LLMHealthResponse(BaseModel):
    status: str
    provider: str
    model: str
    configured: bool
    message: str | None = None


class LLMGenerationTestRequest(BaseModel):
    prompt: str = "In one sentence, say that Gemini is connected for CreatorLens AI."


class LLMGenerationTestResponse(BaseModel):
    status: str
    provider: str
    model: str
    generated_text: str | None = None
    message: str | None = None


class ChatMessage(BaseModel):
    message_id: str
    session_id: str
    project_id: str
    role: ChatRole
    content: str
    created_at: str
    citations: list["Citation"] | None = None


class ChatSession(BaseModel):
    session_id: str
    project_id: str
    created_at: str
    updated_at: str


class ChatHistoryResponse(BaseModel):
    project_id: str
    session_id: str
    messages: list[ChatMessage]


class CreateChatSessionResponse(BaseModel):
    project_id: str
    session_id: str
    message: str


class ChatRequest(BaseModel):
    objective: ComparisonObjective | None = None
    message: str
    session_id: str | None = None


class ChatStreamRequest(BaseModel):
    objective: ComparisonObjective | None = None
    message: str
    session_id: str | None = None
    submission_id: UUID | None = None


class Citation(BaseModel):
    project_id: str | None = None
    content_id: str | None = None
    evidence_id: str | None = None
    evidence_revision: str | None = None
    start_time: float | None = None
    end_time: float | None = None
    slot: str | None = None
    platform: str
    source_type: str
    citation_label: str
    text: str
    score: float | None = None


class RagContext(BaseModel):
    _request_plan = PrivateAttr(default=None)
    _evidence_manifest = PrivateAttr(default=None)
    _prepared_prompt = PrivateAttr(default=None)
    intelligence: dict | None = None
    project_id: str
    intent: QuestionIntent
    structured_context: str
    retrieved_context: str
    citations: list[Citation]
    retrieval_run_id: str | None = None
    retrieval_latency_ms: int | None = None
    retrieved_chunk_count: int = 0
    source_balance: dict[str, int] = Field(default_factory=dict)


class ChatStreamEvent(BaseModel):
    event: str
    data: dict


class AssistantFinalResponse(BaseModel):
    session_id: str
    answer: str
    citations: list[Citation]

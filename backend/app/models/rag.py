from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr

from app.schemas.retrieval import RetrievalMode


RagPlatform = Literal["youtube", "instagram", "facebook"]
RagSlot = Literal["content_1", "content_2"]
RagSourceType = Literal["metadata", "description", "hook", "transcript"]
IndexProjectStatus = Literal["indexed", "failed"]
VectorIndexStatus = Literal["ready", "pending", "reindex_required", "unavailable"]


class EmbeddingHealthResponse(BaseModel):
    status: str
    model_name: str
    vector_size: int | None = None
    message: str | None = None


class VectorStoreHealthResponse(BaseModel):
    status: str
    collection: str
    qdrant_configured: bool
    collections: list[str] = Field(default_factory=list)
    message: str | None = None


class RagChunk(BaseModel):
    chunk_id: str
    project_id: str
    content_id: str | None = None
    slot: RagSlot | None = None
    platform: RagPlatform
    source_type: RagSourceType
    chunk_index: int
    start_time: float | None = None
    end_time: float | None = None
    title: str | None = None
    creator: str | None = None
    text: str
    evidence_revision: str | None = None
    content_hash: str
    chunk_hash: str | None = None
    embedding_hash: str | None = None
    citation_label: str
    qdrant_point_id: str | None = None
    embedding_model_name: str | None = None
    embedding_model_version: str | None = None


class OwnedIndexChunk(RagChunk):
    """Internal point namespace for a fenced worker's staged publication."""

    publication_id: str


class ContentChunkCount(BaseModel):
    slot: str | None = None
    label: str
    platform: str
    chunks: int


class ChunkBuildResponse(BaseModel):
    project_id: str
    total_chunks: int
    youtube_chunks: int
    instagram_chunks: int
    facebook_chunks: int = 0
    chunks_by_platform: dict[str, int] = Field(default_factory=dict)
    chunks_by_slot: dict[str, int] = Field(default_factory=dict)
    chunks_by_source_type: dict[str, int] = Field(default_factory=dict)
    content_chunk_counts: list[ContentChunkCount] = Field(default_factory=list)
    chunks: list[RagChunk] = Field(default_factory=list)


class IndexProjectResponse(BaseModel):
    project_id: str
    status: IndexProjectStatus
    embedding_model: str
    qdrant_collection: str
    total_chunks: int
    youtube_chunks: int
    instagram_chunks: int
    facebook_chunks: int = 0
    chunks_by_platform: dict[str, int] = Field(default_factory=dict)
    chunks_by_slot: dict[str, int] = Field(default_factory=dict)
    chunks_by_source_type: dict[str, int] = Field(default_factory=dict)
    content_chunk_counts: list[ContentChunkCount] = Field(default_factory=list)
    message: str | None = None


class RagChunkListResponse(BaseModel):
    project_id: str
    vector_index_status: VectorIndexStatus = "pending"
    total_chunks: int
    chunks: list[RagChunk] = Field(default_factory=list)


class RetrieveRequest(BaseModel):
    _comparative: bool | None = PrivateAttr(default=None)
    _source_types_by_slot: dict[str, str] = PrivateAttr(default_factory=dict)

    purpose: Literal["assistant", "evidence_search"] = "assistant"
    query: str
    top_k: int = 6
    platform: RagPlatform | None = None
    slot: RagSlot | None = None
    source_type: RagSourceType | None = None
    retrieval_mode: RetrievalMode | None = None


class RetrievalMatchDetails(BaseModel):
    rank: int
    vector_match: bool
    semantic_similarity: float
    keyword_overlap: float
    matching_terms: list[str] = Field(default_factory=list)
    contributions: dict[str, float] = Field(default_factory=dict)


class RetrievalDiagnostics(BaseModel):
    policy_version: str = "evidence-retrieval-1.0.0"
    embedding_model: str
    embedding_version: str | None
    vector_index_status: VectorIndexStatus = "pending"
    strategy: str = "Qdrant vector search + deterministic hybrid reranking"
    vector_matches: int
    eligible_candidates: int
    returned_by_slot: dict[str, int] = Field(default_factory=dict)
    weights: dict[str, float] = Field(default_factory=dict)


class RetrievedChunk(BaseModel):
    match_details: RetrievalMatchDetails | None = None
    evidence_revision: str | None = None
    chunk_id: str | None = None
    content_id: str | None = None
    slot: str | None = None
    platform: str
    source_type: str
    score: float
    chunk_index: int | None = None
    start_time: float | None = None
    end_time: float | None = None
    title: str | None = None
    creator: str | None = None
    citation_label: str
    text: str


class RetrieveResponse(BaseModel):
    purpose: Literal["assistant", "evidence_search"] = "assistant"
    diagnostics: RetrievalDiagnostics | None = None
    evidence_limitations: list[str] = Field(default_factory=list)
    project_id: str
    query: str
    retrieval_mode: RetrievalMode = RetrievalMode.TRANSCRIPT_DEEP
    retrieval_run_id: str | None = None
    retrieval_latency_ms: int | None = None
    structured_metadata_used: bool = False
    applied_platform: RagPlatform | None = None
    applied_slot: RagSlot | None = None
    applied_source_type: RagSourceType | None = None
    total_results: int
    results: list[RetrievedChunk] = Field(default_factory=list)

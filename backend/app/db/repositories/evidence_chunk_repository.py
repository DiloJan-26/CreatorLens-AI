from __future__ import annotations

from typing import Any

from sqlalchemy import case, delete, select
from sqlalchemy.orm import Session

from app.db.models.evidence_chunk import EvidenceChunk
from app.db.models.project import Project
from app.db.repositories._utils import utc_now
from app.db.repositories.retired_vectors import check_vector_links
from app.models.rag import RagChunk


class EvidenceChunkRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def replace(self, project_id: str, chunks: list[RagChunk]) -> None:
        if any(chunk.project_id != project_id for chunk in chunks):
            raise ValueError("Evidence links must belong to the publication project.")
        if any(chunk.qdrant_point_id or getattr(chunk, "publication_id", None) for chunk in chunks):
            self.session.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
            check_vector_links(self.session, (getattr(chunk, "publication_id", None) for chunk in chunks),
                               (chunk.qdrant_point_id for chunk in chunks))
        self.session.execute(
            delete(EvidenceChunk).where(EvidenceChunk.project_id == project_id)
        )
        timestamp = utc_now()
        self.session.add_all(
            [
                EvidenceChunk(
                    id=chunk.chunk_id,
                    project_id=chunk.project_id,
                    content_item_id=chunk.content_id,
                    slot=chunk.slot,
                    platform=chunk.platform,
                    source_type=chunk.source_type,
                    chunk_index=chunk.chunk_index,
                    start_time=chunk.start_time,
                    end_time=chunk.end_time,
                    title=chunk.title,
                    creator=chunk.creator,
                    text=chunk.text,
                    evidence_revision=chunk.evidence_revision,
                    content_hash=chunk.content_hash,
                    chunk_hash=chunk.chunk_hash,
                    embedding_hash=chunk.embedding_hash,
                    embedding_model_name=chunk.embedding_model_name,
                    embedding_model_version=chunk.embedding_model_version,
                    citation_label=chunk.citation_label,
                    qdrant_point_id=chunk.qdrant_point_id,
                    publication_id=getattr(chunk, "publication_id", None),
                    created_at=timestamp,
                )
                for chunk in chunks
            ]
        )
        self.session.flush()

    def list(
        self, project_id: str, platform: str | None = None
    ) -> list[dict[str, Any]]:
        slot_order = case(
            (EvidenceChunk.slot == "content_1", 0),
            (EvidenceChunk.slot == "content_2", 1),
            else_=2,
        )
        platform_order = case(
            (EvidenceChunk.platform == "youtube", 0),
            (EvidenceChunk.platform == "instagram", 1),
            else_=2,
        )
        statement = select(EvidenceChunk).where(
            EvidenceChunk.project_id == project_id
        )
        if platform is not None:
            statement = statement.where(EvidenceChunk.platform == platform)
        chunks = self.session.scalars(
            statement.order_by(slot_order, platform_order, EvidenceChunk.chunk_index, EvidenceChunk.id)
        ).all()
        return [self.to_record(chunk) for chunk in chunks]

    def update_qdrant_point_id(self, chunk_id: str, point_id: str) -> bool:
        chunk = self.session.get(EvidenceChunk, chunk_id)
        if chunk is None:
            return False
        project_id = chunk.project_id
        self.session.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
        chunk = self.session.get(EvidenceChunk, chunk_id, populate_existing=True)
        if chunk is None or chunk.project_id != project_id:
            return False
        check_vector_links(self.session, (chunk.publication_id,), (point_id,))
        chunk.qdrant_point_id = point_id
        self.session.flush()
        return True

    def reusable_point_ids(
        self, embedding_hashes: list[str]
    ) -> dict[str, str]:
        if not embedding_hashes:
            return {}
        chunks = self.session.scalars(
            select(EvidenceChunk).where(
                EvidenceChunk.embedding_hash.in_(embedding_hashes),
                EvidenceChunk.qdrant_point_id.is_not(None),
            )
        ).all()
        return {
            str(chunk.embedding_hash): str(chunk.qdrant_point_id)
            for chunk in chunks
            if chunk.embedding_hash and chunk.qdrant_point_id
        }

    @staticmethod
    def to_record(chunk: EvidenceChunk) -> dict[str, Any]:
        record = {
            "chunk_id": chunk.id,
            "project_id": chunk.project_id,
            "content_id": chunk.content_item_id,
            "slot": chunk.slot,
            "platform": chunk.platform,
            "source_type": chunk.source_type,
            "chunk_index": chunk.chunk_index,
            "start_time": chunk.start_time,
            "end_time": chunk.end_time,
            "title": chunk.title,
            "creator": chunk.creator,
            "text": chunk.text,
            "evidence_revision": chunk.evidence_revision,
            "content_hash": chunk.content_hash,
            "chunk_hash": chunk.chunk_hash,
            "embedding_hash": chunk.embedding_hash,
            "embedding_model_name": chunk.embedding_model_name,
            "embedding_model_version": chunk.embedding_model_version,
            "citation_label": chunk.citation_label,
            "qdrant_point_id": chunk.qdrant_point_id,
        }
        if chunk.publication_id is not None:
            record["publication_id"] = chunk.publication_id
        return record

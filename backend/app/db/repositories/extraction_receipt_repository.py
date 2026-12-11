"""Check receipts against the current SQL evidence under the project lock."""

from sqlalchemy import select

from app.db.models.content_item import ContentItem
from app.db.models.extraction_receipt import ExtractionReceipt
from app.db.repositories.content_item_repository import ContentItemRepository
from app.db.repositories.evidence_chunk_repository import EvidenceChunkRepository
from app.db.repositories.metadata_repository import MetadataRepository
from app.db.repositories.transcript_repository import TranscriptRepository
from app.schemas.ingestion import IngestionJobStatus
from app.services.evidence_quality import EVIDENCE_POLICY_VERSION, has_usable_analysis_evidence
from app.services.execution_authority import reject
from app.services.hash_service import hash_payload, hash_transcript


SLOTS = ("content_1", "content_2")


def source_fingerprint(session, item, snapshot) -> str | None:
    raw = snapshot.raw_payload
    if not isinstance(raw, dict):
        return None
    evidence = raw.get("transcript_evidence")
    if not isinstance(evidence, dict) or evidence.get("policy_version") != EVIDENCE_POLICY_VERSION or not evidence.get("revision"):
        return None
    record = MetadataRepository.merge_record(ContentItemRepository.base_record(item), snapshot)
    if any(raw.get(field) != record[field] for field in (
        "slot", "platform", "url", "extraction_status", "transcript_available", "transcript_segment_count",
    )):
        return None
    for field in ("created_at", "updated_at", "last_extraction_cache_hit", "last_embedding_reused"):
        record.pop(field)
    segments = TranscriptRepository(session).list_for_content_item(item.id)
    if len(segments) != item.transcript_segment_count or bool(segments) != item.transcript_available:
        return None
    if any((row["project_id"], row["slot"], row["platform"]) !=
           (item.project_id, item.slot, item.platform) for row in segments):
        return None
    transcript = [
        {key: row[key] for key in ("segment_index", "start_time", "end_time", "text")}
        for row in segments
    ]
    if hash_transcript(transcript) != item.transcript_hash or not item.content_hash or not item.metadata_hash:
        return None
    return hash_payload({"metadata": record, "raw_metadata": raw})


def verify_receipt(session, claim, project, slot, boundary):
    receipt = session.get(ExtractionReceipt, (claim.job_id, slot), populate_existing=True)
    generation = claim.generation if claim.phase == "extraction" else claim.extraction_generation
    if receipt is None:
        reject("EXTRACTION_RECEIPT_MISSING", boundary, claim, slot=slot)
    if (receipt.reservation_id, receipt.execution_generation) != (claim.reservation_id, generation):
        reject("EXTRACTION_RECEIPT_EXECUTION_MISMATCH", boundary, claim, slot=slot)
    item = session.scalar(select(ContentItem).where(
        ContentItem.project_id == project.id, ContentItem.slot == slot,
    ).execution_options(populate_existing=True))
    snapshot = MetadataRepository(session).latest_for_item(item.id) if item is not None else None
    if (
        snapshot is None or snapshot.id != receipt.snapshot_id or snapshot.project_id != project.id
        or item.url != getattr(project, f"{slot}_url") or item.platform != getattr(project, f"{slot}_platform")
    ):
        reject("EXTRACTION_RECEIPT_SOURCE_MISMATCH", boundary, claim, slot=slot)
    if source_fingerprint(session, item, snapshot) != receipt.source_fingerprint:
        reject("EXTRACTION_RECEIPT_REVISION_MISMATCH", boundary, claim, slot=slot)
    return item, snapshot


def verify_receipts(session, claim, project, boundary):
    accepted = {}
    for slot in SLOTS:
        item, snapshot = verify_receipt(session, claim, project, slot, boundary)
        if item.extraction_status not in {"ready", "partial"} or not has_usable_analysis_evidence(item, snapshot.raw_payload):
            reject("EXTRACTION_RECEIPT_INELIGIBLE", boundary, claim, slot=slot)
        accepted[slot] = (item, snapshot)
    return accepted


def verified_publication_digest(session, claim, accepted, boundary):
    records = EvidenceChunkRepository(session).list(claim.project_id)
    if not records or any(
        row["slot"] not in accepted or not row["qdrant_point_id"]
        or row.get("publication_id") != claim.publication_id
        or (row["content_id"], row["platform"], row["evidence_revision"]) != (
            accepted[row["slot"]][0].id,
            accepted[row["slot"]][0].platform,
            accepted[row["slot"]][1].raw_payload["transcript_evidence"]["revision"],
        )
        for row in records
    ):
        reject("EXECUTION_PUBLICATION_MISMATCH", boundary, claim)
    return hash_payload(records)


def verify_completion(session, claim, job, project, target):
    boundary = "job_completion"
    accepted = verify_receipts(session, claim, project, boundary)
    expected = (
        IngestionJobStatus.READY
        if all(item.extraction_status == "ready" and item.transcript_available for item, _ in accepted.values())
        else IngestionJobStatus.PARTIAL_READY
    )
    if target != expected or not job.index_publication_digest or (
        verified_publication_digest(session, claim, accepted, boundary) != job.index_publication_digest
    ):
        reject("EXECUTION_PUBLICATION_MISMATCH", boundary, claim)

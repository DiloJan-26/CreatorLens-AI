import json
from types import SimpleNamespace

import pytest

from app.llm.structured_output_service import parse_structured_output
from app.models.chat import Citation
from app.models.rag import RetrievedChunk, RetrieveResponse
from app.rag import context_builder, evidence_manifest, intelligence_context
from app.services import storage_compat_service
from app.services.provider_admission import provider_input_size
from tests.unit.test_request_routing import current


def citation(i, *, slot="content_1", text="Same source wording about dopamine.", label=None,
             at=0, source="transcript", score=.8):
    return Citation(project_id="p", content_id=slot, evidence_id=f"e{i}", slot=slot, platform="youtube",
                    evidence_revision=f"rev-{slot}", source_type=source,
                    start_time=at, end_time=at+1, text=text, citation_label=label or f"Source {i}", score=score)


def select(retrieved, *, canonical=None, limit=65536, comparative=False):
    sources, duplicates = evidence_manifest.bind_citations([*(canonical or []), *retrieved])
    return evidence_manifest.finalize_manifest(
        project_id="p", scope=("content_1", "content_2"), snapshot="fixture",
        canonical=[c for c in sources if c.score is None], retrieved=[c for c in sources if c.score is not None],
        base_bytes=202, byte_limit=limit, comparative=comparative, removed_redundant=duplicates,
    )


def test_full_passage_budget_preserves_exact_presented_text():
    first = citation(1, text="a" * 900 + " ending of first")
    second = citation(2, text="a" * 14000 + " secret ending")
    result = select([first, second])
    assert result.entries == (first,)
    assert json.loads(result.catalog)[0]["text"] == first.text
    assert first.text in result.retrieved_context and "secret ending" not in result.catalog
    assert result.omitted_by_budget == 1


def test_count_and_utf8_budgets_use_same_final_entries():
    distinct = [citation(i, at=i) for i in range(25)]
    count_limited = select(distinct)
    assert len(count_limited.entries) == 20 and count_limited.omitted_by_budget == 5
    cjk = citation(1, text="\u65e5" * 4000)
    unicode = select([cjk], limit=9000)
    assert len(cjk.text) < 9000 and len(cjk.text.encode("utf-8")) > 9000
    assert unicode.entries == () and unicode.catalog == "[]" and unicode.input_bytes == 202
    boundary = select([cjk]).input_bytes
    assert select([cjk], limit=boundary).entries == (cjk,)
    assert select([cjk], limit=boundary - 1).entries == ()


def test_required_canonical_budget_is_explicit():
    with pytest.raises(evidence_manifest.EvidenceBudgetError, match="configured message budget"):
        select([], canonical=[citation(1, source="metadata", score=None)], limit=203)


def test_same_labels_distinct_identity_and_conflicting_repeated_id():
    first = citation(1, label="Collision")
    other_video = citation(2, label="Collision", slot="content_2")
    later = citation(3, label="Collision", at=4)
    changed = first.model_copy(update={"text": "Different binding under the same ID"})
    result = select([first, other_video, later, first])
    assert [c.evidence_id for c in result.entries] == ["e1", "e2", "e3"]
    assert len({c.citation_label for c in result.entries}) == 3
    assert result.catalog == select([first, other_video, later, first]).catalog
    assert [c.evidence_id for c in select([first, changed, other_video]).entries] == ["e2"]


def test_exact_overlap_reduced_without_losing_unique_attributable_text():
    hook = citation(1, source="hook")
    copies = [hook, citation(2), citation(3, at=5),
              citation(4, text=hook.text + " Another useful point."),
              citation(5, slot="content_2")]
    result = select(copies)
    assert [c.evidence_id for c in result.entries] == ["e1", "e3", "e4", "e5"]
    assert result.removed_redundant == 1


def test_final_comparative_support_distinguishes_budget_loss(monkeypatch):
    first, second, other = citation(1), citation(2, at=2), citation(3, slot="content_2")
    monkeypatch.setattr(evidence_manifest, "RETRIEVED_CHAR_LIMIT", 120)
    assert select([first, second, other], comparative=True).entries == (first, other)
    monkeypatch.setattr(evidence_manifest, "RETRIEVED_CHAR_LIMIT", 60)
    result = select([first, second, other], comparative=True)
    assert result.diagnostics["ranked_supported_slots"] == ["content_1", "content_2"]
    assert result.diagnostics["presented_retrieved_slots"] == ["content_1"]
    assert "content_2" in result.diagnostics["budget_omitted_slots"]


def test_manifest_reserves_each_operations_eligible_video_before_filling_budget(monkeypatch):
    first = [citation(1, text="An opening example."), citation(2, slot="content_2", text="A series introduction.")]
    second = [citation(3, at=3, text="A practical example later."), citation(4, slot="content_2", at=4, text="A technical explanation later.")]
    long = citation(5, at=8, text="Additional ranked evidence. " * 100)
    monkeypatch.setattr(evidence_manifest, "CITATION_LIMIT", 4)
    manifest = evidence_manifest.finalize_manifest(
        project_id="p", scope=("content_1", "content_2"), snapshot="fixture",
        canonical=[], retrieved=[long, *first, *second], base_bytes=202, byte_limit=65536,
        comparative=True, operation_sources={1: [long, *first], 2: second},
    )
    assert manifest.entries == (*first, *second)
    assert manifest.omitted_by_budget == 1


def install_chunks(monkeypatch, sources):
    ctx = intelligence_context.build_intelligence_context("p", "Explain the opening")
    decision = ctx["summary"]["goal_comparison"]
    records = []
    for c in sources:
        records.append({
            **c.model_dump(exclude={"evidence_id"}), "chunk_id": c.evidence_id,
            "evidence_revision": c.evidence_revision if c.evidence_revision == "stale" else decision[c.slot]["transcript_revision"],
        })
    monkeypatch.setattr(storage_compat_service, "get_rag_chunks", lambda _: records)
    monkeypatch.setattr(context_builder, "retrieve_project_chunks", lambda **kw: RetrieveResponse(
        project_id="p", query=kw["request"].query, total_results=len(records),
        results=[RetrievedChunk.model_validate(r) for r in records],
    ))


def test_final_context_rejects_omitted_suffix_wrong_slot_stale_and_fabricated_id(monkeypatch, current):
    long = citation(2, text="a" * 14000 + "UNPRESENTED END")
    stale = citation(3).model_copy(update={"evidence_revision": "stale"})
    install_chunks(monkeypatch, [citation(1), long, stale, citation(4, slot="content_2")])
    question = "Explain Content 1's opening"
    ctx = context_builder.build_rag_context("p", question)
    manifest = ctx._evidence_manifest
    assert [c.evidence_id for c in manifest.entries if c.score is not None] == ["e1"]
    assert ctx.intelligence["presented_evidence"]["budget_omitted"] == 1
    assert all(c.slot == "content_1" for c in manifest.entries)
    base = intelligence_context.canonical_answer(ctx.intelligence, question, ctx.intent,
                                                 ctx.citations, request=ctx._request_plan)
    presented = next(e for e in base.evidence if e.evidence_id == "e1")
    for change in ({"excerpt":"UNPRESENTED END"}, {"evidence_id":"e2"}, {"evidence_id":"forged"},
                   {"claim":'The passage says "UNPRESENTED END".'}):
        payload = base.model_dump(mode="json")
        payload["evidence"] = [presented.model_copy(update=change).model_dump(mode="json")]
        parsed = parse_structured_output(json.dumps(payload), base.answer_type, canonical_context=ctx.intelligence,
                                        citations=ctx.citations, question=question, intent=ctx.intent,
                                        resolved_request=ctx._request_plan)
        assert parsed.used_fallback and parsed.grounding_outcome == "fallback"
        assert not parsed.answer.explanation and parsed.rejected_components >= 1
        assert "UNPRESENTED END" not in parsed.answer.model_dump_json()
        assert {e.evidence_id for e in parsed.answer.evidence}.isdisjoint({"e2", "forged"})


def test_actual_preview_and_prepared_messages_obey_utf8_budget(monkeypatch, current):
    question = "Explain Content 1's opening"
    install_chunks(monkeypatch, [citation(1, text="\u65e5" * 9000), citation(2, text="Dopamine and focus wording.")])
    base = context_builder.build_rag_context("p", question)
    baseline_size = provider_input_size(base._prepared_prompt.messages)
    monkeypatch.setattr(context_builder, "get_settings", lambda: SimpleNamespace(provider_input_byte_limit=baseline_size-3000))
    reduced = context_builder.build_rag_context("p", question)
    assert [c.evidence_id for c in reduced.citations if c.score is not None] == ["e2"]
    assert reduced._evidence_manifest.input_bytes == provider_input_size(reduced._prepared_prompt.messages)
    assert reduced._evidence_manifest.input_bytes <= baseline_size-3000
    monkeypatch.setattr(context_builder, "get_settings", lambda: SimpleNamespace(provider_input_byte_limit=1))
    with pytest.raises(evidence_manifest.EvidenceBudgetError):
        context_builder.build_rag_context("p", question)


def test_empty_retrieved_manifest_returns_insufficiency_without_provider_prompt(monkeypatch, current):
    install_chunks(monkeypatch, [citation(1, text="long " * 3000)])
    question = "Summarize Content 1"
    context = context_builder.build_rag_context("p", question)
    answer = context_builder.build_direct_answer_if_possible("p", question, context)
    assert context._prepared_prompt is None
    assert not context._evidence_manifest.retrieved_context
    assert context.intelligence["presented_evidence"]["budget_omitted"] == 1
    assert context.intelligence["presented_evidence"]["provider_message_bytes"] is None
    assert answer and "enough source evidence" in answer["answer"]

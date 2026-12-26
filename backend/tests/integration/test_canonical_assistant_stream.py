"""Exercise canonical SSE, memory and telemetry with zero live provider access."""
import asyncio
import json
from google.genai import errors, types
from tests.native_gemini_double import fake_native_llm, sdk_response
from types import SimpleNamespace
import pytest
from app.rag import chat_service,context_builder,intelligence_context
from app.models.chat import ChatStreamRequest,ChatMessage,ChatSession
from app.models.rag import RetrieveResponse
from app.services import storage_compat_service
from tests.unit.test_assistant_intelligence import configure,semantic,PROJECT


def decode(event):
    lines=event.strip().splitlines()
    return lines[0].removeprefix('event: ').strip(),json.loads(lines[1].removeprefix('data: '))


@pytest.mark.parametrize('mode',['deterministic','generated','malformed','blocked','truncated','invalid_contract','missing_explanation','unsupported_explanation','wrong_citation','timeout','rate_limited','changed','input_rejected','admission_rejected','settlement_failed','citation_write_failed','cleanup_failed','cost_write_retry'])
def test_sse_preserves_canonical_answer_and_tracks_real_execution(monkeypatch,mode):
    project=configure(monkeypatch,semantic('content_1',{'verbal_hook_clarity':'partial'}),semantic('content_2'))
    monkeypatch.setattr(context_builder,'retrieve_project_chunks',lambda **kwargs:RetrieveResponse(project_id=PROJECT,query='Explain the opening',total_results=0,results=[]))
    monkeypatch.setattr(storage_compat_service,'get_rag_chunks',lambda project_id:[])
    question='Who wins under Reach?' if mode=='deterministic' else 'Why is this hook clearer?'
    expected_context=intelligence_context.build_intelligence_context(PROJECT,question,'reach')
    expected=intelligence_context.canonical_answer(expected_context,question,'performance_reasoning' if mode=='deterministic' else 'hook_analysis')
    counts={'admissions':0,'invoke':0,'provider':[],'complete':[],'failed':[],'cost':[],'messages':[],'citations':[],'annotations':[],'settlements':[]}
    from app.services import provider_admission
    def admit(*args,**kwargs):
        counts['admissions']+=1
        if mode=='admission_rejected':
            from fastapi import HTTPException
            raise HTTPException(429,'Synthetic limit')
        return "mocked-stream-admission"  # Explicit synthetic admission; no provider/database call.
    monkeypatch.setattr(provider_admission,'admit_current',admit)
    def finish(*args, **kwargs):
        counts['settlements'].append(kwargs)
        if mode == 'settlement_failed':
            raise RuntimeError("synthetic settlement details")
    monkeypatch.setattr(provider_admission, 'finish', finish)
    if mode=='input_rejected':
        def reject_input(*args):
            from fastapi import HTTPException
            raise HTTPException(413,'Synthetic input bound')
        monkeypatch.setattr(provider_admission,'check_input',reject_input)
    monkeypatch.setattr(chat_service,'create_or_get_session',lambda **kwargs:ChatSession(session_id='session',project_id=PROJECT,created_at='now',updated_at='now'))
    def add(**kwargs):
        counts['messages'].append(kwargs)
        return ChatMessage(message_id='message-'+str(len(counts['messages'])),session_id='session',project_id=PROJECT,role=kwargs['role'],content=kwargs['content'],created_at='now')
    monkeypatch.setattr(chat_service,'add_message',add)
    monkeypatch.setattr(chat_service,'get_recent_messages',lambda **kwargs:[])
    monkeypatch.setattr(chat_service,'get_project_runtime_signals',lambda project_id:SimpleNamespace(cache_hit=None,cache_miss=None,transcript_provider=None,transcript_fallback_used=None,embedding_reused=None))
    monkeypatch.setattr(chat_service,'start_llm_run',lambda **kwargs:counts['provider'].append(kwargs) or 'run')
    def annotate(*args, **kwargs):
        counts['annotations'].append(kwargs)
        if mode == 'cleanup_failed' and 'end_to_end_latency_ms' in kwargs:
            raise RuntimeError("synthetic telemetry details")
    monkeypatch.setattr(chat_service, 'annotate_operation', annotate)
    monkeypatch.setattr(chat_service,'complete_llm_run',lambda *args,**kwargs:counts['complete'].append(kwargs))
    def fail(run_id,*,error_code,usage=None,retrieval_latency_ms=None,llm_latency_ms=None,langsmith_trace_id=None,provider_invocation_count=None):
        counts['failed'].append(dict(error_code=error_code,usage=usage,provider_invocation_count=provider_invocation_count,retrieval_latency_ms=retrieval_latency_ms,llm_latency_ms=llm_latency_ms,langsmith_trace_id=langsmith_trace_id))
    monkeypatch.setattr(chat_service,'fail_llm_run',fail)
    def record_cost(**kwargs):
        counts['cost'].append(kwargs)
        return mode != 'cost_write_retry' or len(counts['cost']) > 1
    monkeypatch.setattr(chat_service, 'record_cost_event', record_cost)
    def save_citations(**kwargs):
        if mode == 'citation_write_failed':
            raise RuntimeError("synthetic citation details")
        counts['citations'].extend(kwargs['citations'])
    monkeypatch.setattr(chat_service, 'save_chat_citations', save_citations)
    class MockLlm:
        async def ainvoke(self,messages):
            counts['invoke']+=1
            assert 'untrusted data' in messages[0].content
            if mode=='timeout':raise TimeoutError('Synthetic timeout')
            if mode=='rate_limited':
                raise errors.ClientError(429, {"error": {"status": "RESOURCE_EXHAUSTED", "message": "Synthetic rate limit"}})
            if mode=='blocked':
                return types.GenerateContentResponse(
                    prompt_feedback=types.GenerateContentResponsePromptFeedback(block_reason="SAFETY"),
                    usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=125, total_token_count=125),
                )
            if mode=='changed':project['content_items'][0]['views']=999999
            payload=expected.model_dump(mode='json')
            if mode in {'generated', 'wrong_citation'}:
                payload['key_reasons']=['The cited spoken passage introduces the topic.']
                source=next(e for e in expected.evidence if e.source_type in {'opening','hook','transcript'})
                payload['explanation']=[dict(text='The inspected passage says "'+source.excerpt+'".',citation_labels=[source.citation_label])]
                if mode=='wrong_citation':
                    payload['evidence'] = [dict(source.model_dump(mode='json'), evidence_id="unpresented-id")]
            if mode=='unsupported_explanation':
                source=next(e for e in expected.evidence if e.source_type in {'opening','hook','transcript'})
                payload['explanation']=[dict(text='The hook guarantees increased audience retention.',
                    citation_labels=[source.citation_label])]
            if mode=='invalid_contract':
                payload['winner'] = "invented"
            if mode=='missing_explanation':
                del payload['explanation']
            if mode=='truncated':
                return sdk_response(json.dumps(payload), {'input_tokens':100,'output_tokens':25,'total_tokens':125}, finish="MAX_TOKENS")
            return SimpleNamespace(content='bad json' if mode=='malformed' else json.dumps(payload),usage_metadata={'input_tokens':100,'output_tokens':25,'total_tokens':125})
    def llm(**kwargs):
        if mode=='deterministic':raise AssertionError('Deterministic answers must bypass Gemini.')
        assert kwargs['max_retries']==0 and kwargs['timeout']==30
        return fake_native_llm(MockLlm().ainvoke)
    monkeypatch.setattr(chat_service,'get_llm',llm)
    async def collect():return [decode(event) async for event in chat_service.stream_chat_answer(PROJECT,ChatStreamRequest(message=question,objective='reach'))]
    events=asyncio.run(collect())
    final=counts['annotations'][-1]
    if mode in {'input_rejected','admission_rejected'}:
        assert counts['invoke']==0 and counts['cost'][0]['provider_invocation_count']==0
        assert final['telemetry']['outcome']=='rejected' and final['telemetry']['failure_category']=='admission'
        assert counts['failed'][0]['llm_latency_ms'] is None
        assert any(name=='error' for name,data in events)
        assert not any(name=='structured_answer' for name,data in events)
        if mode=='input_rejected':assert counts['settlements'][0]['known_not_invoked'] is True
        else:assert not counts['settlements']
        return
    if mode in {'settlement_failed', 'citation_write_failed'}:
        assert counts['invoke'] == counts['admissions'] == len(counts['settlements']) == 1
        assert len(counts['cost']) == 1
        assert counts['cost'][0]['admitted_operation_id'] == 'mocked-stream-admission'
        assert counts['settlements'][0] == {'known_response': True, 'known_not_invoked': False}
        expected_code = 'PROVIDER_SETTLEMENT_FAILED' if mode == 'settlement_failed' else 'PERSISTENCE_FAILED'
        assert [data['code'] for name, data in events if name == 'error'] == [expected_code]
        assert not any(name == 'done' for name, _ in events)
        assert any(name == 'structured_answer' for name, _ in events)
        assert 'synthetic' not in events[-1][1]['message']
        return
    assert not any(name=='error' for name,data in events)
    structured=[data for name,data in events if name=='structured_answer']
    assert len(structured)==1
    if mode=='changed':assert structured[0]['answer']['evidence_status']=='evidence_changed'
    else:assert structured[0]['answer']['winner']==expected.winner
    assert structured[0]['answer']['objective']==expected.objective
    if mode=='generated':
        assert structured[0]['answer']['explanation']
        assert '## Explanation' in counts['messages'][1]['content']
    assert len(counts['messages'])==2 and counts['messages'][1]['role']=='assistant'
    assert sum(name=='done' for name,data in events)==1 and sum(name=='citations' for name,data in events)==1
    assert bool(counts['citations'])==(mode!='changed')
    assert 'Confidence:' not in counts['messages'][1]['content']
    if mode=='deterministic':
        assert final['telemetry']['outcome']=='deterministic_answer'
        assert counts['admissions']==0
        assert counts['invoke']==0 and counts['provider'][0]['llm_provider']=='internal'
        assert counts['cost'][0]['usage'].total_tokens==0
    else:
        assert counts['admissions']==1
        assert any('provider_operation_id' in row.get('telemetry',{}) for row in counts['annotations'])
        assert counts['invoke']==1 and counts['provider'][0]['llm_provider']=='gemini'
        if mode in {'timeout', 'rate_limited'}:
            assert final['telemetry']['outcome']=='provider_fallback'
            assert final['telemetry']['failure_category']==('timeout' if mode=='timeout' else 'provider_limit')
            assert counts['settlements'] == [{'known_response': False, 'known_not_invoked': False}]
            assert 'validation' not in final['telemetry']
            assert counts['failed'][0]['error_code']=='ASSISTANT_PROVIDER_FAILURE'
            assert counts['failed'][0]['provider_invocation_count']==1
            assert counts['cost'][0]['usage'].total_tokens is None
        else:
            assert counts['cost'][0]['usage'].total_tokens==125
            assert final['telemetry']['validation']['used_fallback']==structured[0]['fallback_used']
            assert final['telemetry']['validation']['warning_count']==len(structured[0]['warnings'])
            assert counts['settlements'] == [{'known_response': True, 'known_not_invoked': False}]
            structural = {'malformed': 'invalid_json', 'blocked': 'blocked', 'truncated': 'incomplete',
                          'invalid_contract': 'invalid_contract', 'missing_explanation': 'invalid_contract',
                          'wrong_citation': 'accepted', 'unsupported_explanation': 'accepted'}
            if mode in structural:
                assert final['telemetry']['native_generation']['structure'] == structural[mode]
            if mode=='wrong_citation':
                assert final['telemetry']['native_generation']['grounding'] == 'fallback'
                assert not structured[0]['answer']['explanation']
                assert all(item['evidence_id'] != 'unpresented-id' for item in counts['citations'])
            elif mode in structural:
                assert final['telemetry']['outcome']=='validation_fallback'
            if mode=='unsupported_explanation':
                assert final['telemetry']['native_generation']['grounding']=='fallback'
                assert not structured[0]['answer']['explanation']
            if mode=='missing_explanation':
                assert final['telemetry']['native_generation']['grounding']=='not_run'
                assert not structured[0]['answer']['explanation']
    assert len(counts['cost']) == (2 if mode == 'cost_write_retry' else 1)
    if mode == 'cost_write_retry':
        assert counts['cost'][0] == counts['cost'][1]
    assert counts['cost'][0]['provider_invocation_count']==(0 if mode=='deterministic' else 1)
    if mode in {'malformed','blocked','truncated','invalid_contract','missing_explanation','timeout','rate_limited'}:assert structured[0]['fallback_used'] and structured[0]['warnings']


@pytest.mark.parametrize('question,selected,expected',[
    ('How many likes does Content 1 have?','engagement','engagement'),
    ('Which has more views?','engagement','reach'),
    ('Which has more views?',None,'reach'),
    ('Which has higher engagement?',None,'engagement'),
    ('Compare their opening hooks.',None,'creative_quality'),
    ('Explain the available evidence.',None,'balanced'),
])
def test_context_preview_preserves_request_objective_without_inference(monkeypatch,question,selected,expected):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.chat import router
    configure(monkeypatch)
    monkeypatch.setattr(context_builder,'retrieve_project_chunks',lambda **kwargs:RetrieveResponse(project_id=PROJECT,query=question,total_results=0,results=[]))
    monkeypatch.setattr(storage_compat_service,'get_rag_chunks',lambda project_id:[])
    app=FastAPI();app.include_router(router)
    with TestClient(app) as client:
        response=client.post(f'/api/projects/{PROJECT}/chat/context-preview',json={'message':question,'objective':selected})
        assert response.status_code==200
        assert response.json()['intelligence']['selected_objective']==expected
        assert client.post(f'/api/projects/{PROJECT}/chat/stream',json={'message':question,'objective':'virality'}).status_code==422

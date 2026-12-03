/* Synthetic telemetry for UI acceptance; never published as live results. */
export function observabilityFixture() {
  const modelRun = {
    id:'model-run',project_id:'owned-project',session_id:'session-a',retrieval_run_id:'retrieval-a',langsmith_trace_id:'trace-a',
    status:'COMPLETED',llm_provider:'gemini',llm_model:'gemini-3.5-flash-lite',prompt_name:'comparison_answer',prompt_version:'2.1.0',
    operation_type:'rag_assistant_generation',execution_mode:'runtime',provider_invocation_count:1,
    input_tokens:6803,output_tokens:946,total_tokens:7749,retrieved_chunk_count:6,source_balance:{content_1:3,content_2:3},
    retrieval_latency_ms:450,llm_latency_ms:9320,end_to_end_latency_ms:9970,context_latency_ms:510,deterministic_latency_ms:null,
    cache_hit:false,cache_miss:true,transcript_provider:'fixture',transcript_fallback_used:false,embedding_reused:true,error_code:null,
    created_at:'2026-11-27T10:00:00Z',completed_at:'2026-11-27T10:00:10Z',
    telemetry:{usage:{input_tokens:6803,output_tokens:946,candidate_tokens:846,thinking_tokens:100,cached_input_tokens:0,provider_total_tokens:7749}},
    cost_events:[{estimated_cost_usd:'0.0044059',estimate_details:{status:'estimated',reason:'Token inference estimate only; actual billed cost unavailable.',
      policy_version:'synthetic-pricing-1',model:'gemini-3.5-flash-lite',service_tier:'standard',
      components:{input_cost_usd:'0.0020409',cached_input_cost_usd:'0',output_cost_usd:'0.002365'}}}],
  };
  const deterministic = {...modelRun,id:'metric-run',operation_type:'deterministic_metric_answer',llm_provider:'internal',llm_model:'deterministic_metric_answer',
    prompt_name:'deterministic_metric_answer',provider_invocation_count:0,input_tokens:0,output_tokens:0,total_tokens:0,retrieved_chunk_count:0,
    llm_latency_ms:0,retrieval_latency_ms:null,end_to_end_latency_ms:25,context_latency_ms:20,deterministic_latency_ms:5,
    langsmith_trace_id:null,source_balance:{},telemetry:{usage:{input_tokens:0,output_tokens:0}},cost_events:[{estimated_cost_usd:'0',estimate_details:{status:'not_applicable',reason:'Deterministic response; no model invocation.'}}],
    created_at:'2026-11-27T10:02:00Z',completed_at:'2026-11-27T10:02:01Z'};
  return {project_id:'owned-project',totals:{event_count:2,total_operations:2,model_invocations:1,input_tokens:6803,output_tokens:946,total_tokens:7749,
    estimated_cost_usd:'0.0044059',priced_subtotal_usd:'0.0044059',inference_events:1,priced_inference_events:1,unpriced_inference_events:0,
    deterministic_operations:1,legacy_invocation_unknown:0,legacy_estimate_events:0,pricing_coverage:1,verified_pricing_coverage:1,cost_status:'complete'},
    analytics:{operations:{rag_assistant_generation:1,deterministic_metric_answer:1},latencies:{
      gemini_inference:{samples:1,mean_ms:9320,p50_ms:9320,p95_ms:9320},semantic_inference:{samples:0,mean_ms:null,p50_ms:null,p95_ms:null},
      retrieval:{samples:1,mean_ms:450,p50_ms:450,p95_ms:450},end_to_end:{samples:2,mean_ms:4997.5,p50_ms:4997.5,p95_ms:9472.75},
      deterministic_processing:{samples:1,mean_ms:5,p50_ms:5,p95_ms:5},context_preparation:{samples:2,mean_ms:265,p50_ms:265,p95_ms:485.5}},
      daily:[{date:'2026-11-26',operations:0,model_invocations:0},{date:'2026-11-27',operations:2,model_invocations:1}],
      latency_policy:'Independent runtime timing populations. Model inference excludes deterministic operations; request duration is not time-to-first-token.'},runs:[modelRun,deterministic]};
}

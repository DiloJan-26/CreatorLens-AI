/* Synthetic telemetry for UI acceptance; never published as live results. */
export function observabilityFixture(operation=null) {
  const modelRun = {
    id:'model-run',project_id:'owned-project',session_id:'session-a',retrieval_run_id:'retrieval-a',langsmith_trace_id:'trace-a',
    status:'COMPLETED',llm_provider:'gemini',llm_model:'gemini-3.5-flash-lite',prompt_name:'comparison_answer',prompt_version:'2.1.0',
    operation_type:'rag_assistant_generation',execution_mode:'runtime',provider_invocation_count:1,
    input_tokens:6803,output_tokens:946,total_tokens:7749,retrieved_chunk_count:6,source_balance:{content_1:3,content_2:3},
    retrieval_latency_ms:450,llm_latency_ms:9320,end_to_end_latency_ms:9970,context_latency_ms:510,deterministic_latency_ms:null,
    cache_hit:false,cache_miss:true,transcript_provider:'fixture',transcript_fallback_used:false,embedding_reused:true,error_code:null,
    created_at:'2026-11-27T10:00:00Z',completed_at:'2026-11-27T10:00:10Z',
    telemetry:{outcome:'validated_answer',deployment_revision:'offline-fixture-release',validation:{used_fallback:false,warning_count:0},usage:{input_tokens:6803,output_tokens:946,candidate_tokens:846,thinking_tokens:100,cached_input_tokens:0,provider_total_tokens:7749},
      native_generation:{thinking_level:'medium',finish_reason:'STOP',structure:'accepted',grounding:'partial',provider_output_produced:true,
        decoded_components:4,accepted_components:3,rejected_components:1,rendered_components:3,rejection_reasons:{citation_scope:1,raw_prompt_marker:1},
        suggestions:[{operation:2,requested:2,delivered:2,raw_response:'private_response_marker'}],raw_prompt:'private_prompt_marker'},
      answer_routing:{continuation:'independent',operations:[{kind:'analysis',slots:['content_1','content_2'],
        eligible:{content_1:2,content_2:1},presented:{content_1:1,content_2:1},coverage:{content_1:'presented',content_2:'presented'},
        presented_types:{content_1:['description','private_transcript_marker'],content_2:['opening']}}]}},
    cost_events:[{estimated_cost_usd:'0.0044059',estimate_details:{status:'estimated',reason:'Token inference estimate only; actual billed cost unavailable.',
      policy_version:'synthetic-pricing-1',model:'gemini-3.5-flash-lite',service_tier:'standard',
      components:{input_cost_usd:'0.0020409',cached_input_cost_usd:'0',output_cost_usd:'0.002365'}}}],
  };
  const deterministic = {...modelRun,id:'metric-run',operation_type:'deterministic_metric_answer',llm_provider:'internal',llm_model:'deterministic_metric_answer',
    prompt_name:'deterministic_metric_answer',provider_invocation_count:0,input_tokens:0,output_tokens:0,total_tokens:0,retrieved_chunk_count:0,
    llm_latency_ms:0,retrieval_latency_ms:null,end_to_end_latency_ms:25,context_latency_ms:20,deterministic_latency_ms:5,
    langsmith_trace_id:null,source_balance:{},telemetry:{outcome:'deterministic_answer',usage:{input_tokens:0,output_tokens:0}},cost_events:[{estimated_cost_usd:'0',estimate_details:{status:'not_applicable',reason:'Deterministic response; no model invocation.'}}],
    created_at:'2026-11-27T10:02:00Z',completed_at:'2026-11-27T10:02:01Z'};
  const response={project_id:'owned-project',totals:{event_count:2,total_operations:2,model_invocations:1,input_tokens:6803,output_tokens:946,total_tokens:7749,
    estimated_cost_usd:'0.0044059',priced_subtotal_usd:'0.0044059',inference_events:1,priced_inference_events:1,unpriced_inference_events:0,
    deterministic_operations:1,legacy_invocation_unknown:0,legacy_estimate_events:0,pricing_coverage:1,verified_pricing_coverage:1,cost_status:'complete',
    complete_model_calls:1,partial_model_calls:0,unpriced_model_calls:0},
    analytics:{reliability:{recorded_operations:2,completed_operations:2,failed_operations:0,running_operations:0,failure_rate:0,failure_categories:{},outcomes:{validated_answer:1,deterministic_answer:1},classified_operations:2,unknown_outcomes:0,validation_assessed:1,validation_fallbacks:0,validation_warning_operations:0,validation_warning_count:0},operations:{rag_assistant_generation:1,deterministic_metric_answer:1},latencies:{
      gemini_inference:{samples:1,mean_ms:9320,p50_ms:9320,p95_ms:9320},semantic_inference:{samples:0,mean_ms:null,p50_ms:null,p95_ms:null},
      retrieval:{samples:1,mean_ms:450,p50_ms:450,p95_ms:450},end_to_end:{samples:2,mean_ms:4997.5,p50_ms:4997.5,p95_ms:9472.75},
      deterministic_processing:{samples:1,mean_ms:5,p50_ms:5,p95_ms:5},context_preparation:{samples:2,mean_ms:265,p50_ms:265,p95_ms:485.5}},
      daily:[{date:'2026-11-26',operations:0,model_invocations:0},{date:'2026-11-27',operations:2,model_invocations:1}],
      latency_policy:'Independent runtime timing populations. Model inference excludes deterministic operations; request duration is not time-to-first-token.'},runs:[modelRun,deterministic]};
  if(operation==='rag_assistant_generation'){
    response.runs=[modelRun];response.totals={...response.totals,event_count:1,total_operations:1,deterministic_operations:0};
    response.analytics.operations={rag_assistant_generation:1};
    response.analytics.reliability={...response.analytics.reliability,recorded_operations:1,completed_operations:1,classified_operations:1,outcomes:{validated_answer:1}};
    response.analytics.daily=[{date:'2026-11-27',operations:1,model_invocations:1}];
    response.analytics.latencies.end_to_end={samples:1,mean_ms:9970,p50_ms:9970,p95_ms:9970};
    response.analytics.latencies.context_preparation={samples:1,mean_ms:510,p50_ms:510,p95_ms:510};
    response.analytics.latencies.deterministic_processing={samples:0,mean_ms:null,p50_ms:null,p95_ms:null};
  }else if(operation==='deterministic_metric_answer'){
    response.runs=[deterministic];response.totals={...response.totals,event_count:1,total_operations:1,model_invocations:0,input_tokens:0,output_tokens:0,total_tokens:0,estimated_cost_usd:'0',priced_subtotal_usd:'0',inference_events:0,priced_inference_events:0,pricing_coverage:null,verified_pricing_coverage:null,complete_model_calls:0};
    response.analytics.operations={deterministic_metric_answer:1};
    response.analytics.reliability={...response.analytics.reliability,recorded_operations:1,completed_operations:1,classified_operations:1,validation_assessed:0,outcomes:{deterministic_answer:1}};
    response.analytics.daily=[{date:'2026-11-27',operations:1,model_invocations:0}];
    response.analytics.latencies.gemini_inference={samples:0,mean_ms:null,p50_ms:null,p95_ms:null};
    response.analytics.latencies.retrieval={samples:0,mean_ms:null,p50_ms:null,p95_ms:null};
    response.analytics.latencies.end_to_end={samples:1,mean_ms:25,p50_ms:25,p95_ms:25};
    response.analytics.latencies.context_preparation={samples:1,mean_ms:20,p50_ms:20,p95_ms:20};
  }else if(operation==='diagnostic_generation'){
    const diagnostic={...modelRun,id:'check-run',operation_type:operation,prompt_name:operation,telemetry:{outcome:'diagnostic_passed'}};
    response.runs=[diagnostic];
    response.totals={...response.totals,event_count:1,total_operations:1,deterministic_operations:0};
    response.analytics.operations={diagnostic_generation:1};
  }else if(operation==='semantic_feature_extraction'){
    response.runs=[];
    response.totals={event_count:0,total_operations:0,model_invocations:0,input_tokens:0,output_tokens:0,total_tokens:0,
      estimated_cost_usd:null,cost_status:'not_measured',complete_model_calls:0,partial_model_calls:0,unpriced_model_calls:0};
    response.analytics={operations:{},daily:[]};
  }
  return {...response,operation_type:operation};
}

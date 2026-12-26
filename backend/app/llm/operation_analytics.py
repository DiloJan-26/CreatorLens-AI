"""Whole-scope timing populations; no history pagination or deterministic-zero dilution."""
from collections import defaultdict
from datetime import UTC
import math
from sqlalchemy import select
from app.db.models.llm_observability import LlmRun
from app.db.repositories.cost_repository import CostRepository
from app.llm.operation_telemetry import operation_scope, OUTCOMES, FAILURE_CATEGORIES


def distribution(values):
    values=sorted(v for v in values if v is not None)
    def percentile(p):
        if not values:return None
        x=(len(values)-1)*p;lo=math.floor(x);hi=math.ceil(x)
        return values[lo]+(values[hi]-values[lo])*(x-lo)
    return dict(samples=len(values),mean_ms=sum(values)/len(values) if values else None,p50_ms=percentile(.5),p95_ms=percentile(.95))


def operation_analytics(session,project_id=None,*,owner_id=None,operation_type=None):
    scope = operation_scope(project_id, owner_id, operation_type)
    query=select(LlmRun.operation_type,LlmRun.execution_mode,LlmRun.provider_invocation_count,LlmRun.llm_provider,
        LlmRun.llm_model,LlmRun.llm_latency_ms,LlmRun.retrieval_latency_ms,LlmRun.end_to_end_latency_ms,
        LlmRun.deterministic_latency_ms,LlmRun.context_latency_ms,LlmRun.status,LlmRun.created_at,
        LlmRun.telemetry,LlmRun.error_code).where(scope)
    buckets=defaultdict(list);operations=defaultdict(int);days=defaultdict(lambda:dict(operations=0,model_invocations=0));legacy=0;excluded=0
    statuses=defaultdict(int);outcomes=defaultdict(int);failures=defaultdict(int)
    assessed=0;fallbacks=0;warning_operations=0;warnings=0
    for op,mode,count,provider,model,inference,retrieval,end,det,context,status,created,telemetry,error in session.execute(query):
        if mode not in {None,'runtime'}:
            excluded+=1;continue
        operations[op or 'legacy_unclassified']+=1
        statuses[status]+=1
        telemetry=telemetry if isinstance(telemetry,dict) else {}
        outcome=telemetry.get('outcome')
        outcomes[outcome if isinstance(outcome,str) and outcome in OUTCOMES else 'unknown']+=1
        if status=='FAILED':
            category=telemetry.get('failure_category')
            failures[category if isinstance(category,str) and category in FAILURE_CATEGORIES else 'unknown']+=1
        validation=telemetry.get('validation')
        if op=='rag_assistant_generation' and isinstance(validation,dict) and type(validation.get('used_fallback')) is bool and type(validation.get('warning_count')) is int and validation['warning_count']>=0:
            assessed+=1;fallbacks+=int(validation['used_fallback'])
            warnings+=validation['warning_count'];warning_operations+=int(validation['warning_count']>0)
        utc_day = created.astimezone(UTC).date() if created.tzinfo else created.date()
        day=days[utc_day.isoformat()];day['operations']+=1;day['model_invocations']+=count or 0
        if count is None:legacy+=1
        if count==1 and provider=='gemini' and inference is not None:
            buckets['gemini_inference'].append(inference)
            if op=='semantic_feature_extraction':buckets['semantic_inference'].append(inference)
        if retrieval is not None:buckets['retrieval'].append(retrieval)
        if end is not None:buckets['end_to_end'].append(end)
        if det is not None:buckets['deterministic_processing'].append(det)
        if context is not None:buckets['context_preparation'].append(context)
    for day, costs in CostRepository(session).daily(scope):
        days[day].update(costs)
    names=('gemini_inference','semantic_inference','retrieval','end_to_end','deterministic_processing','context_preparation')
    total=sum(operations.values());failed=statuses['FAILED']
    reliability=dict(recorded_operations=total,completed_operations=statuses['COMPLETED'],failed_operations=failed,
        running_operations=statuses['RUNNING'],failure_rate=failed/total if total else None,
        failure_categories=dict(failures),outcomes=dict(outcomes),classified_operations=total-outcomes['unknown'],
        unknown_outcomes=outcomes['unknown'],validation_assessed=assessed,validation_fallbacks=fallbacks,
        validation_warning_operations=warning_operations,validation_warning_count=warnings)
    return dict(latencies={k:distribution(buckets[k]) for k in names},operations=dict(operations),daily=[dict(date=k,**v) for k,v in sorted(days.items())],reliability=reliability,
        excluded_evaluation_operations=excluded,legacy_latency_excluded=legacy,latency_policy='Single-invocation runtime attempts with known duration, including failed attempts; legacy unknown invocation counts excluded. End-to-end is server request processing, not time-to-first-token.')

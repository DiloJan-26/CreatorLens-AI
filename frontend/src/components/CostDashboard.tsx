"use client";

import { LlmAvailabilityCheck } from "./AiReasoningStatus";
import { useAccount } from "./AccountProvider";
import { EngineeringLockButton } from "./EngineeringAccess";
import { PageHeading, Icon } from "./ui";
import { useCallback, useEffect, useMemo, useState, useRef } from "react";

import { getCostMetrics } from "@/lib/api";
import {
  getActiveProjectId,
  subscribeToActiveProject,
} from "@/lib/app-session";
import type {
  CostMetricsResponse,
  LlmRunSummary,
  NumericValue,
  OperationType,
} from "@/types/cost";

type Scope = "account" | "comparison";
type DashboardScope = { initialScope?: Scope; initialProjectId?: string };

export function CostDashboard(props: DashboardScope) {
  const { account } = useAccount();
  if (!account) return null;
  return <AccountCostDashboard key={account.id} {...props} />;
}

function AccountCostDashboard({initialScope = "account", initialProjectId}: DashboardScope) {
  const [scope, setScope] = useState<Scope>(initialScope);
  const [comparisonId, setComparisonId] = useState<string | null>(initialProjectId ?? null);
  const projectId = scope === "comparison" ? comparisonId : null;
  const [scopeReady, setScopeReady] = useState(false);
  const [refreshRevision, setRefreshRevision] = useState(0);
  const requestVersion = useRef(0);
  const [metrics, setMetrics] = useState<CostMetricsResponse | null>(null);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [operationType, setOperationType] = useState<OperationType | null>(null);

  const loadMetrics = useCallback(async () => {
    const version = ++requestVersion.current;
    setIsLoading(true);
    setError(null);

    try {
      const response = await getCostMetrics(projectId, 50, operationType);
      if (version !== requestVersion.current) return;
      if (response.project_id !== projectId) throw new Error("The telemetry response used a different scope.");
      if ((response.operation_type ?? null) !== operationType) throw new Error("The telemetry response used a different operation filter.");
      setMetrics(response);
      setSelectedRunId((current) =>
        response.runs.some((run) => run.id === current)
          ? current
          : (response.runs[0]?.id ?? null),
      );
    } catch (loadError) {
      if (version === requestVersion.current) setError(errorMessage(loadError));
    } finally {
      if (version === requestVersion.current) setIsLoading(false);
    }
  }, [projectId, operationType]);

  const invalidateRequests = useCallback(() => {
    requestVersion.current++;
  }, []);

  const clearScope = useCallback(() => {
    invalidateRequests();
    setMetrics(null);
    setSelectedRunId(null);
    setError(null);
    setIsLoading(true);
  }, [invalidateRequests]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      const selected = initialProjectId ?? getActiveProjectId();
      setComparisonId(selected);
      if (!selected) setScope("account");
      setScopeReady(true);
    }, 0);
    return () => window.clearTimeout(timer);
  }, [initialProjectId]);

  useEffect(() => {
    const unsubscribe = subscribeToActiveProject((next) => {
      if (next === comparisonId) return;
      if (scope === "comparison") clearScope();
      setComparisonId(next);
      if (!next) setScope("account");
    });
    return unsubscribe;
  }, [clearScope, comparisonId, scope]);

  useEffect(() => {
    if (!scopeReady) return;
    const timer = window.setTimeout(() => {
      void loadMetrics();
    }, 0);
    return () => {
      window.clearTimeout(timer);
      invalidateRequests();
    };
  }, [loadMetrics, scopeReady, refreshRevision, invalidateRequests]);

  function switchScope(next: Scope) {
    if (next === scope || (next === "comparison" && !comparisonId)) return;
    clearScope();
    setScope(next);
  }

  const selectedRun = useMemo(
    () =>
      metrics?.runs.find((run) => run.id === selectedRunId) ??
      metrics?.runs[0] ??
      null,
    [metrics, selectedRunId],
  );

  const averages = useMemo(
    () => ({
      retrieval: metrics?.analytics?.latencies?.retrieval?.mean_ms ?? null,
      llm: metrics?.analytics?.latencies?.gemini_inference?.mean_ms ?? null,
    }),
    [metrics],
  );

  return (
    <main className="page-container engineering-view">
      <div className="mx-auto max-w-7xl space-y-8">
        <PageHeading
          eyebrow="Engineering"
          title="LLM Observability"
          titleAction={<LlmAvailabilityCheck key={projectId ?? "account"} projectId={projectId}
            onCompleted={()=>setRefreshRevision(value=>value+1)}/>}
          icon="chart"
          action={
            <div className="engineering-header-actions">
            <button
              className="button-secondary"
              onClick={() => void loadMetrics()}
              disabled={isLoading}
            >
              <Icon name="refresh" size={15} />
              {isLoading ? "Refreshing..." : "Refresh telemetry"}
            </button><EngineeringLockButton/></div>
          }
        />
        <div className="engineering-meta flex flex-wrap gap-3 justify-between items-center">
          <p className="muted text-sm">
            {projectId ? `Selected comparison ${shortId(projectId)}` : "All comparisons"}
          </p>
          {isLoading ? (
            <span role="status" className="muted text-sm">
              Loading telemetry...
            </span>
          ) : error ? (
            <span className="muted text-sm">Refresh incomplete</span>
          ) : (
            <CoverageBadge run={metrics?.runs[0] ?? null} aggregate={!projectId}/>
          )}
        </div>
        <div className="obs-operation-filter" role="group" aria-label="Observability scope">
          <button type="button" aria-pressed={scope === "comparison"} disabled={!comparisonId} onClick={()=>switchScope("comparison")}>Selected comparison</button>
          <button type="button" aria-pressed={scope === "account"} onClick={()=>switchScope("account")}>All comparisons</button>
        </div>
        <div className="obs-operation-filter" role="group" aria-label="Operation filter">
          {([[null,"All operations"],["rag_assistant_generation","RAG Assistant"],["deterministic_metric_answer","Metric answers"],["diagnostic_generation","LLM checks"]] as const).map(([value,label])=><button type="button" key={value??"all"} aria-pressed={operationType===value} onClick={()=>{
            if(value===operationType)return;
            clearScope(); setOperationType(value);
          }}>{label}</button>)}
        </div>
        {error ? <ErrorBanner message={error} onRetry={loadMetrics} /> : null}

        {isLoading && !metrics ? (
          <DashboardSkeleton />
        ) : metrics ? (
          <>
            {error && (
              <p role="status" className="notice">
                Cached telemetry
              </p>
            )}
            <SummaryCards metrics={metrics} averages={averages} />
            <ReliabilityPanels metrics={metrics}/>
            <OperationCoverage metrics={metrics} />
            <div className="engineering-grid">
              <UsagePanel metrics={metrics} averages={averages} />
              {projectId && <RunInspection run={selectedRun} />}
            </div>
            {projectId && <RunHistory
              runs={metrics.runs}
              selectedRunId={selectedRun?.id ?? null}
              onSelect={setSelectedRunId}
            />}
          </>
        ) : null}
      </div>
    </main>
  );
}

export function SummaryCards({
  metrics,
  averages,
}: {
  metrics: CostMetricsResponse;
  averages: { retrieval: number | null; llm: number | null };
}) {
  const {cost_status: costStatus, estimated_cost_usd: estimate} = metrics.totals;
  const knownZero = metrics.totals.model_invocations === 0 && !!metrics.totals.deterministic_operations
    && !metrics.totals.legacy_invocation_unknown && estimate != null && Number(estimate) === 0;
  const noOperations = (metrics.totals.total_operations ?? metrics.totals.event_count) === 0;
  const cards = [
    {
      label: "Application operations",
      value: formatInteger(metrics.totals.total_operations ?? metrics.totals.event_count),
      note: `${formatInteger(metrics.totals.model_invocations)} model ${metrics.totals.model_invocations === 1 ? "call" : "calls"}`,
    },
    {
      label: "Reported tokens",
      value: formatInteger(metrics.totals.total_tokens),
      note: `${formatInteger(metrics.totals.input_tokens)} in · ${formatInteger(metrics.totals.output_tokens)} out`,
    },
    {
      label: costStatus === "partial" ? "Partial inference estimate" : "Inference estimate",
      value: formatCost(costStatus === "partial" ? metrics.totals.priced_subtotal_usd ?? null : estimate),
      note: noOperations ? "No operations recorded" : costStatus === "partial" ? "Pricing incomplete" : estimate == null ? "Pricing unavailable"
        : knownZero ? "No model calls" : costStatus === "legacy_unverified" ? "Unverified estimate" : "Paid-tier equivalent",
    },
    {
      label: "Mean model latency",
      value:
        knownZero ? "Not applicable" : averages.llm === null ? "Unavailable" : formatDuration(averages.llm),
      note: knownZero ? "No model calls" :
        `${formatInteger(metrics.analytics?.latencies?.gemini_inference?.samples)} inference ${metrics.analytics?.latencies?.gemini_inference?.samples === 1 ? "sample" : "samples"}`,
    },
  ];

  return (
    <section className="engineering-stats" aria-label="LLM operations summary">
      {cards.map((card, index) => (
        <article key={card.label} className="engineering-stat">
          <span className="stat-icon">
            <Icon
              name={["tokens", "chart", "cost", "clock"][index]}
              size={21}
            />
          </span>
          <p className="stat-label">{card.label}</p>
          <p className="stat-value">{card.value}</p>
          <p className="stat-note">{card.note}</p>
        </article>
      ))}
    </section>
  );
}

export function UsagePanel({ metrics }: { metrics: CostMetricsResponse; averages?: { retrieval: number | null; llm: number | null } }) {
  const input = metrics.totals.input_tokens;
  const output = metrics.totals.output_tokens;
  const total = input != null && output != null ? input + output : null;
  const operations = Object.entries(metrics.analytics?.operations ?? {}).filter(([, count]) => Number.isFinite(count) && count >= 0);
  const operationTotal = operations.reduce((sum, [, count]) => sum + count, 0);
  const days = [...(metrics.analytics?.daily ?? [])].sort((a, b) => a.date.localeCompare(b.date)).slice(-7);
  const dailyMax = Math.max(1, ...days.flatMap(day => [day.operations, day.model_invocations]));
  return <section className="observability-panel" aria-label="Token usage and activity">
    <PanelTitle icon="tokens" title="Token usage" />
    <div className="obs-token-values"><div><span className="obs-key obs-input">Input</span><strong>{formatInteger(input)}</strong></div><div><span className="obs-key obs-output">Output</span><strong>{formatInteger(output)}</strong></div></div>
    {total != null && total > 0 ? <div className="obs-token-track" role="img" aria-label={`${input} input tokens and ${output} output tokens`}><span className="obs-token-input" style={{width:`${input! / total * 100}%`}}/><span className="obs-token-output" style={{width:`${output! / total * 100}%`}}/></div> : <p className="obs-empty-inline">{total === 0 ? "No tokens recorded" : "Token split not reported"}</p>}
    <div className="obs-section-heading"><h3>Operation mix</h3><span>{operations.length ? `${formatInteger(operationTotal)} recorded` : "Not recorded"}</span></div>
    {operations.length ? <div className="obs-operation-list">{operations.map(([name, count]) => <div key={name}><span>{operationLabel(name)}</span><div className="obs-mini-track"><span style={{width:`${operationTotal ? count / operationTotal * 100 : 0}%`}}/></div><strong>{formatInteger(count)}</strong></div>)}</div> : <p className="obs-empty-inline">No operation breakdown recorded.</p>}
    <div className="obs-section-heading"><h3>Recent activity</h3><span>UTC / recorded days</span></div>
    {days.length ? <>
      <div className="obs-activity-chart" role="img" aria-label="Daily application operations and model calls">
        {days.map(day => {
          const counts = `${day.operations} operations, ${day.model_invocations} model calls`;
          const pricing = day.partial_model_calls == null || day.unpriced_model_calls == null ? "" :
            `, ${day.partial_model_calls} partial estimates, ${day.unpriced_model_calls} unpriced calls`;
          return <div className="obs-activity-day" key={day.date} title={`${day.date}: ${counts}${pricing}`}>
            <div className="obs-activity-bars">
              <span className="obs-activity-operations" style={{height:`${day.operations / dailyMax * 100}%`}}/>
              <span className="obs-activity-calls" style={{height:`${day.model_invocations / dailyMax * 100}%`}}/>
            </div>
            <span>{day.date.slice(5)}</span><span className="sr-only">{counts}{pricing}</span>
          </div>;
        })}
      </div>
      <div className="obs-chart-legend"><span className="obs-key obs-input">Operations</span><span className="obs-key obs-output">Model calls</span></div>
    </> : <p className="obs-empty-inline">No activity recorded.</p>}
  </section>;
}

function RunHistory({
  runs,
  selectedRunId,
  onSelect,
}: {
  runs: LlmRunSummary[];
  selectedRunId: string | null;
  onSelect: (runId: string) => void;
}) {
  return (
    <section className="rounded-3xl border border-slate-200 bg-white p-6 shadow-sm">
      <p className="text-xs font-semibold uppercase tracking-[0.16em] text-teal-700">
        History
      </p>
      <h2 className="mt-2 text-xl font-semibold">Recent intelligence operations</h2>
      <div className="mt-5 max-h-[760px] space-y-3 overflow-y-auto pr-1">
        {runs.map((run) => {
          const active = run.id === selectedRunId;
          return (
            <button
              type="button"
              key={run.id}
              onClick={() => onSelect(run.id)}
              aria-pressed={active}
              className={`w-full rounded-2xl border p-4 text-left transition ${
                active
                  ? "border-teal-400 bg-teal-50"
                  : "border-slate-200 hover:border-slate-300 hover:bg-slate-50"
              }`}
            >
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <p className="truncate text-sm font-semibold">
                    {run.operation_type ? operationLabel(run.operation_type) : friendlyPrompt(run.prompt_name)}
                  </p>
                  <p className="mt-1 truncate text-xs text-slate-500">
                    {run.llm_model}
                  </p>
                </div>
                <RunState run={run} />
              </div>
              <div className="mt-4 flex items-center justify-between gap-3 text-xs text-slate-600">
                <span>{formatDate(run.completed_at ?? run.created_at)}</span>
                <span>
                  {run.total_tokens === null
                    ? "Tokens unavailable"
                    : `${formatInteger(run.total_tokens)} tokens`}
                </span>
              </div>
            </button>
          );
        })}
        {runs.length === 0 ? (
          <EmptyState text="No runs available." />
        ) : null}
      </div>
    </section>
  );
}

export function RunInspection({ run }: { run: LlmRunSummary | null }) {
  if (!run) return <section className="observability-panel"><PanelTitle icon="target" title="Run inspector"/><EmptyState text="Select an operation to inspect."/></section>;
  const sourceEntries = Object.entries(run.source_balance ?? {}).filter(([, value]) => typeof value === "number") as [string, number][];
  const usage = run.telemetry?.usage ?? {};
  const noModelCall = run.provider_invocation_count === 0;
  const timings = [
    {label: "Context", value: formatDuration(run.context_latency_ms ?? null)},
    {label: "Retrieval", value: formatDuration(run.retrieval_latency_ms ?? null)},
    {label: "Model", value: noModelCall ? "Not applicable" : formatDuration(run.llm_latency_ms)},
    {label: "End-to-end", value: formatDuration(run.end_to_end_latency_ms ?? null)},
  ];
  if (run.deterministic_latency_ms != null) {
    timings.push({label: "Deterministic", value: formatDuration(run.deterministic_latency_ms)});
  }
  return <section className="observability-panel obs-run-inspector" aria-label="Selected run telemetry">
    <PanelTitle icon="target" title="Run inspector" detail={shortId(run.id)}/>
    <div className="obs-run-heading"><h3>{run.operation_type ? operationLabel(run.operation_type) : friendlyPrompt(run.prompt_name)}</h3><RunState run={run}/></div>
    <div className="obs-run-tags"><span>{run.provider_invocation_count == null ? "Calls not recorded" : `${run.provider_invocation_count} ${run.execution_mode === 'runtime' ? (run.provider_invocation_count === 1 ? 'model call' : 'model calls') : 'invocation markers'}`}</span><span>{run.execution_mode ?? "Mode not recorded"}</span></div>
    <div className="obs-outcome-row"><span className={`obs-badge ${["validated_answer","deterministic_answer","diagnostic_passed"].includes(run.telemetry?.outcome??"")?"obs-positive":"obs-caution"}`}>{outcomeLabel(run.telemetry?.outcome??"unknown")}</span>{run.telemetry?.failure_category&&<span>{friendlyLabel(run.telemetry.failure_category)}</span>}{run.telemetry?.validation&&<span>{run.telemetry.validation.warning_count} validation warnings</span>}</div>
    <dl className="obs-run-identity"><div><dt>Provider</dt><dd>{run.llm_provider}</dd></div><div><dt>Model</dt><dd>{run.llm_model}</dd></div><div><dt>Prompt</dt><dd>{run.prompt_name ?? "Not recorded"}{run.prompt_version ? ` / v${run.prompt_version}` : ""}</dd></div></dl>
    <div className="obs-run-timings">{timings.map(({label, value}) => <div key={label}><span>{label}</span><strong>{value}</strong></div>)}</div>
    <div className="obs-run-tokens"><span>Input <strong>{formatInteger(run.input_tokens)}</strong></span><span>Output <strong>{formatInteger(run.output_tokens)}</strong></span><span>Retrieved <strong>{formatInteger(run.retrieved_chunk_count)}</strong></span></div>
    <div className="obs-section-heading"><h3>Cost breakdown</h3><span>USD estimate</span></div>
    {run.cost_events?.length ? run.cost_events.map((event, index) => {
      const estimate = event.estimate_details;
      const partial = estimate?.status === "partial";
      const value = event.estimated_cost_usd ?? (partial ? estimate?.priced_subtotal_usd ?? null : null);
      return <div className="obs-cost-card" key={index}>
        <div className="obs-cost-heading"><strong>{formatCost(value)}</strong><span className={`obs-badge ${event.estimated_cost_usd != null && estimate?.status === 'estimated' ? 'obs-positive' : 'obs-caution'}`}>{partial ? "Partial estimate" : estimate?.status ? friendlyLabel(estimate.status) : "Unverified estimate"}</span></div>
        <dl className="obs-cost-components">{Object.entries(estimate?.components ?? {}).map(([name, cost]) => <div key={name}><dt>{({input_cost_usd:"Input",cached_input_cost_usd:"Cached input",output_cost_usd:"Output + thinking"} as Record<string,string>)[name] ?? friendlyLabel(name)}</dt><dd>{formatCost(cost)}</dd></div>)}</dl>
        <div className="obs-cost-meta"><span>{estimate?.service_tier ?? "Tier not recorded"}</span><span title={estimate?.policy_version}>{estimate?.policy_version ?? "Policy not recorded"}</span></div>
        {estimate?.reason && <p className="muted text-sm">{estimate.reason}</p>}
        {partial && run.input_tokens != null && usage.cached_input_tokens == null && usage.noncached_input_tokens == null
          && <p className="muted text-sm">Cached and uncached input counts were not reported.</p>}
      </div>;
    }) : <p className="obs-empty-inline">{run.operation_type === "deterministic_metric_answer" && noModelCall
      ? "$0.00 inference cost. No model call." : run.provider_invocation_count
        ? "Inference estimate unavailable. No cost event was recorded." : "No stored cost estimate."}</p>}
    {run.error_code && <p className="obs-run-error" role="status"><Icon name="evidence" size={14}/>{run.error_code}</p>}
    <details className="obs-audit-details"><summary>Usage & provenance</summary>
      <dl className="obs-usage-categories"><div><dt>Deployment</dt><dd>{run.telemetry?.deployment_revision??"Not recorded"}</dd></div></dl>
      <dl className="obs-usage-categories">{[["Cached input",usage.cached_input_tokens],["Noncached input",usage.noncached_input_tokens],["Thinking",usage.thinking_tokens],["Provider total",usage.provider_total_tokens]].map(([label,value]) => <div key={String(label)}><dt>{String(label)}</dt><dd>{formatInteger(typeof value === 'number' ? value : null)}</dd></div>)}</dl>
      {usage.completeness === "partial" && <p className="obs-empty-inline">Provider usage is incomplete.</p>}
      {usage.completeness === "unavailable" && <p className="obs-empty-inline">Provider usage is unavailable.</p>}
      <pre>{JSON.stringify({usage: run.telemetry?.usage ?? null, estimates:run.cost_events ?? []},null,2)}</pre>
    </details>
    <AssistantDiagnostics telemetry={run.telemetry} />
    <details className="obs-audit-details"><summary>Retrieval & trace</summary>
      <div className="obs-source-counts">{sourceEntries.map(([source,count]) => <span key={source}>{friendlyLabel(source)} <strong>{count}</strong></span>)}</div>
      <div className="grid gap-2 sm:grid-cols-2 mt-3"><SignalPill label="Extraction cache" value={run.cache_hit}/><SignalPill label="Embedding reused" value={run.embedding_reused}/></div>
      <div className="grid gap-3 mt-3"><TelemetryValue label="LangSmith trace" value={run.langsmith_trace_id ?? "Not recorded"} plain mono/><TelemetryValue label="Session" value={run.session_id ?? "Not recorded"} plain mono/><TelemetryValue label="Retrieval run" value={run.retrieval_run_id ?? "Not recorded"} plain mono/></div>
    </details>
  </section>;
}

const GROUNDING_REASONS = [
  "citation_scope", "exact_quote_required", "general_section_scope", "inexact_quotation",
  "invalid_section_schema", "opening_claim_without_speech", "section_wrong_operation", "suggestion_wrong_operation",
  "uncited_project_fact", "unknown_operation", "unsupported_creative_example", "unsupported_interpretation",
  "unsupported_legacy_component", "unsupported_outcome", "unsupported_source_claim", "unverified_hook_ranking",
  "unverified_number_or_link", "unverified_project_fact_in_suggestion", "wrong_content_target",
];
const ROUTED_OPERATIONS = [
  "analysis", "availability", "general", "limit", "metric", "metric_comparison", "overview",
  "performance", "recommend", "rewrite", "source", "suggest",
];
const EVIDENCE_STATES = ["presented", "excluded_from_context", "no_eligible_evidence", "source_unavailable", "source_availability_unknown"];
const EVIDENCE_TYPES = ["description", "hook", "metadata", "opening", "transcript"];
const FINISH_REASONS = [
  "STOP", "MAX_TOKENS", "SAFETY", "RECITATION", "LANGUAGE", "OTHER", "BLOCKLIST", "PROHIBITED_CONTENT",
  "SPII", "MALFORMED_FUNCTION_CALL", "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT", "UNEXPECTED_TOOL_CALL",
  "TOO_MANY_TOOL_CALLS", "MODEL_ARMOR", "FINISH_REASON_UNSPECIFIED", "UNKNOWN",
];

function diagnosticRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function diagnosticEnum(value: unknown, allowed: readonly string[]): string | null {
  return typeof value === "string" && allowed.includes(value) ? value : null;
}

function diagnosticCount(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;
}

function AssistantDiagnostics({ telemetry }: { telemetry: LlmRunSummary["telemetry"] }) {
  const generation = diagnosticRecord(telemetry?.native_generation);
  const routing = diagnosticRecord(telemetry?.answer_routing);
  const reasons = diagnosticRecord(generation.rejection_reasons);
  const fields = [
    ["Thinking level", diagnosticEnum(generation.thinking_level, ["minimal", "low", "medium", "high"])],
    ["Finish reason", diagnosticEnum(generation.finish_reason, FINISH_REASONS)],
    ["Decoding", diagnosticEnum(generation.structure, ["accepted", "blocked", "empty", "incomplete", "invalid_contract", "invalid_json", "no_response", "not_invoked", "unexpected_response"])],
    ["Grounding", diagnosticEnum(generation.grounding, ["accepted", "partial", "fallback", "not_run"])],
    ["Continuation", diagnosticEnum(routing.continuation, ["resolved", "clarification", "independent"])],
    ["Provider output", typeof generation.provider_output_produced === "boolean" ? (generation.provider_output_produced ? "Yes" : "No") : null],
    ...([
      ["Thinking tokens", "thinking_tokens"], ["Output token cap", "max_output_tokens"],
      ["Decoded components", "decoded_components"], ["Accepted components", "accepted_components"],
      ["Rejected components", "rejected_components"], ["Rendered components", "rendered_components"],
      ["Rendered fallback components", "rendered_fallback_components"],
    ] as const).map(([label, key]) => [label, diagnosticCount(generation[key])]),
  ].filter(([, value]) => value != null);
  const rejections = GROUNDING_REASONS.filter(reason => (diagnosticCount(reasons[reason]) ?? 0) > 0);
  const suggestions = (Array.isArray(generation.suggestions) ? generation.suggestions.slice(0, 24) : [])
    .map(diagnosticRecord).filter(item => diagnosticCount(item.operation) && diagnosticCount(item.requested) && diagnosticCount(item.delivered) != null);
  const evidence = (Array.isArray(routing.operations) ? routing.operations.slice(0, 24) : []).flatMap((value, index) => {
    const operation = diagnosticRecord(value);
    const kind = diagnosticEnum(operation.kind, ROUTED_OPERATIONS);
    const coverage = diagnosticRecord(operation.coverage);
    if (!kind || !Array.isArray(operation.slots)) return [];
    const slots = ["content_1", "content_2"] as const;
    const recordedSlots = new Set(operation.slots);
    return slots.filter(slot => recordedSlots.has(slot) && diagnosticEnum(coverage[slot], EVIDENCE_STATES)).map(slot => {
      const types = diagnosticRecord(operation.presented_types)[slot];
      const labels = Array.isArray(types) ? EVIDENCE_TYPES.filter(type => types.includes(type)) : [];
      return {index: index + 1, kind, slot, status: diagnosticEnum(coverage[slot], EVIDENCE_STATES)!,
        eligible: diagnosticCount(diagnosticRecord(operation.eligible)[slot]),
        presented: diagnosticCount(diagnosticRecord(operation.presented)[slot]), labels};
    });
  });
  if (!fields.length && !rejections.length && !suggestions.length && !evidence.length) return null;
  return <details className="obs-audit-details">
    <summary>Assistant diagnostics</summary>
    <dl className="obs-usage-categories">{fields.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{typeof value === "number" ? formatInteger(value) : friendlyLabel(String(value))}</dd></div>)}</dl>
    {rejections.length > 0 && <section className="mt-3">
      <h4 className="text-sm font-semibold">Grounding rejection codes</h4>
      <ul className="text-xs">{rejections.map(reason => <li key={reason} className="break-all"><code>{reason}</code> · {formatInteger(diagnosticCount(reasons[reason]))}</li>)}</ul>
    </section>}
    {evidence.length > 0 && <section className="mt-3">
      <h4 className="text-sm font-semibold">Evidence coverage</h4>
      <ul className="text-xs">{evidence.map(({index, kind, slot, status, eligible, presented, labels}) => <li key={`${index}-${slot}`}>
        Part {index} · {friendlyLabel(kind)} · {slot === "content_1" ? "Content 1" : "Content 2"} · {formatInteger(presented)} presented / {formatInteger(eligible)} eligible · {friendlyLabel(status)}
        {labels.length > 0 && ` (${labels.map(friendlyLabel).join(", ")})`}
      </li>)}</ul>
    </section>}
    {suggestions.length > 0 && <section className="mt-3">
      <h4 className="text-sm font-semibold">Recommendations</h4>
      <ul className="text-xs">{suggestions.map((item, index) => <li key={index}>
        Part {diagnosticCount(item.operation)} · {diagnosticCount(item.delivered)} delivered / {diagnosticCount(item.requested)} requested
      </li>)}</ul>
    </section>}
  </details>;
}

function TelemetryValue({
  label,
  value,
  plain = false,
  mono = false,
}: {
  label: string;
  value: string;
  plain?: boolean;
  mono?: boolean;
}) {
  return (
    <div
      className={
        plain
          ? "min-w-0"
          : "min-w-0 rounded-2xl border border-slate-200 bg-slate-50 p-4"
      }
    >
      <p className="text-[14px] font-semibold uppercase tracking-[0.12em] text-slate-500">
        {label}
      </p>
      <p
        className={`mt-2 break-words text-sm font-semibold ${
          mono ? "font-mono text-xs" : ""
        }`}
      >
        {value}
      </p>
    </div>
  );
}

function SignalPill({
  label,
  value,
  trueLabel = "Yes",
  falseLabel = "No",
  invert = false,
}: {
  label: string;
  value: boolean | null;
  trueLabel?: string;
  falseLabel?: string;
  invert?: boolean;
}) {
  const state = value == null ? "unknown" : value ? "true" : "false";
  const positive = invert ? state === "false" : state === "true";
  const labelValue =
    state === "unknown" ? "Unavailable" : value ? trueLabel : falseLabel;

  return (
    <div className="signal-pill flex items-center justify-between gap-3 rounded-xl border border-slate-200 bg-slate-50 px-3 py-2.5 text-xs">
      <span className="text-slate-600">{label}</span>
      <span
        className={`font-semibold ${
          state === "unknown"
            ? "text-slate-500"
            : positive
              ? "text-emerald-600"
              : "text-amber-600"
        }`}
      >
        {labelValue}
      </span>
    </div>
  );
}

function CoverageBadge({ run, aggregate = false }: { run: LlmRunSummary | null; aggregate?: boolean }) {
  const covered = Boolean(
    run &&
    run.prompt_version &&
    run.langsmith_trace_id,
  );

  return (
    <span
      className={`inline-flex items-center gap-2 rounded-full px-3 py-1.5 text-xs font-semibold ${
        covered
          ? "bg-emerald-100 text-emerald-800"
          : "bg-amber-100 text-amber-800"
      }`}
    >
      <span
        className={`h-2 w-2 rounded-full ${
          covered ? "bg-emerald-500" : "bg-amber-500"
        }`}
      />
      {aggregate ? "Aggregate view" : run
        ? covered
          ? "Latest run traced"
          : "Latest run untraced"
        : "No runs available"}
    </span>
  );
}

function RunState({ run }: { run: LlmRunSummary }) {
  const completed = run.status === "COMPLETED" && !run.error_code;

  return (
    <span
      className={`rounded-full px-2.5 py-1 text-xs font-semibold ${
        completed
          ? "bg-emerald-100 text-emerald-700"
          : "bg-amber-100 text-amber-700"
      }`}
    >
      {run.status}
    </span>
  );
}

function ErrorBanner({
  message,
  onRetry,
}: {
  message: string;
  onRetry: () => Promise<void>;
}) {
  return (
    <div
      role="alert"
      className="flex flex-col gap-3 rounded-2xl border border-rose-200 bg-rose-50 p-4 text-sm text-rose-800 sm:flex-row sm:items-center sm:justify-between"
    >
      <span>{message}</span>
      <button
        type="button"
        onClick={() => void onRetry()}
        className="font-semibold underline underline-offset-4"
      >
        Try again
      </button>
    </div>
  );
}

function EmptyState({
  text,
  compact = false,
}: {
  text: string;
  compact?: boolean;
}) {
  return (
    <div
      className={`rounded-2xl border border-dashed border-slate-300 text-center text-sm text-slate-500 ${
        compact ? "px-4 py-5" : "px-5 py-10"
      }`}
    >
      {text}
    </div>
  );
}

function DashboardSkeleton() {
  return (
    <div className="space-y-8" aria-label="Loading LLM operations dashboard">
      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        {Array.from({ length: 4 }).map((_, index) => (
          <div
            key={index}
            className="h-32 animate-pulse rounded-2xl bg-slate-200"
          />
        ))}
      </div>
      <div className="h-64 animate-pulse rounded-3xl bg-slate-200" />
    </div>
  );
}

function formatCost(value: NumericValue | null): string {
  if (value == null || (typeof value === "string" && !value.trim())) {
    return "Unavailable";
  }

  const parsed = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(parsed)) {
    return "Unavailable";
  }

  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    minimumFractionDigits: parsed > 0 && parsed < 0.01 ? 8 : 2,
    maximumFractionDigits: 10,
  }).format(parsed);
}

function formatDuration(value: number | null): string {
  if (value == null || !Number.isFinite(value) || value < 0) {
    return "\u2014";
  }

  if (value < 1000) {
    return `${Math.round(value)} ms`;
  }

  return `${(value / 1000).toFixed(2)} s`;
}

function formatInteger(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "Unavailable";
  return new Intl.NumberFormat("en-US").format(value);
}

function formatDate(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? "Unavailable"
    : new Intl.DateTimeFormat("en-US", {
        dateStyle: "medium",
        timeStyle: "short",
      }).format(date);
}

function friendlyPrompt(value: string | null): string {
  return value ? friendlyLabel(value) : "Unversioned prompt";
}

function friendlyLabel(value: string): string {
  return value
    .split("_")
    .filter(Boolean)
    .map((part) => part[0]?.toUpperCase() + part.slice(1))
    .join(" ");
}

function shortId(value: string): string {
  return value.length > 16 ? `${value.slice(0, 8)}…${value.slice(-4)}` : value;
}

function errorMessage(error: unknown): string {
  return error instanceof Error && error.message
    ? error.message
    : "Could not load cost and latency telemetry.";
}


export function OperationCoverage({metrics}: {metrics: CostMetricsResponse}) {
  const totals=metrics.totals;
  const coverage=totals.verified_pricing_coverage;
  const noModelCalls = totals.model_invocations === 0 && !!totals.deterministic_operations && !totals.legacy_invocation_unknown;
  const percent=coverage != null && Number.isFinite(coverage) ? Math.round(coverage*100) : null;
  const calls = totals.model_invocations;
  const coveredCalls = totals.complete_model_calls != null && totals.partial_model_calls != null
    ? totals.complete_model_calls + totals.partial_model_calls : null;
  const anyEstimatePercent = calls != null && calls > 0 && coveredCalls != null
    && coveredCalls >= 0 && coveredCalls <= calls ? Math.round(coveredCalls / calls * 100) : null;
  const latencies=Object.entries(metrics.analytics?.latencies ?? {}).filter(([name]) => name !== "semantic_inference");
  const maxMean=Math.max(1,...latencies.map(([,value]) => value.mean_ms ?? 0));
  return <div className="obs-health-grid">
    <section className="observability-panel obs-pricing-coverage" aria-label="Pricing coverage">
      <PanelTitle icon="shield" title="Pricing coverage" detail={friendlyLabel(totals.cost_status ?? "Not recorded")}/>
      <div className="obs-coverage-overview"><div className="obs-coverage-ring" role="img" aria-label={percent == null ? "Pricing coverage not measured" : `${percent}% of recorded model calls have complete estimates`} style={{background:percent == null ? 'var(--surface-muted)' : `conic-gradient(var(--accent) ${Math.max(0,Math.min(100,percent))}%, var(--surface-muted) 0)`}}><div><strong>{percent == null ? "\u2014" : `${percent}%`}</strong><span>{noModelCalls ? "No model calls" : percent == null ? "Not measured" : "Verified complete"}</span></div></div>
      <div className="obs-coverage-counts">
        <div><span className="obs-key obs-input">Complete estimates</span><strong>{formatInteger(totals.complete_model_calls)}</strong></div>
        <div><span className="obs-key obs-warning">Partial estimates</span><strong>{formatInteger(totals.partial_model_calls)}</strong></div>
        <div><span>Unpriced model calls</span><strong>{formatInteger(totals.unpriced_model_calls)}</strong></div>
        <div><span>Complete or partial estimate</span><strong>{anyEstimatePercent == null ? "Not measured" : `${anyEstimatePercent}%`}</strong></div>
      </div></div>
      <div className="obs-coverage-footer"><div><strong>{formatInteger(totals.deterministic_operations)}</strong><span>Deterministic</span></div><div><strong>{formatInteger(totals.legacy_invocation_unknown)}</strong><span>Unknown calls</span></div><div><strong>{formatInteger(totals.legacy_estimate_events)}</strong><span>Unverified estimates</span></div></div>
    </section>
    <section className="observability-panel obs-latency-panel" aria-label="Latency distributions">
      <PanelTitle icon="clock" title="Latency by stage"/>
      {latencies.length ? <div className="obs-table-scroll"><table className="obs-latency-table"><thead><tr><th>Stage</th><th>Mean</th><th>P50</th><th>P95</th><th>Samples</th></tr></thead><tbody>{latencies.map(([name,value]) => <tr key={name} className={value.samples ? '' : 'obs-no-samples'}><th scope="row"><span>{({gemini_inference:'Model inference',semantic_inference:'Semantic analysis',retrieval:'Retrieval',end_to_end:'End-to-end',deterministic_processing:'Deterministic',context_preparation:'Context preparation'} as Record<string,string>)[name] ?? friendlyLabel(name)}</span><div className="obs-latency-track">{value.samples > 0 && value.mean_ms != null && <span style={{width:`${Math.max(0,Math.min(100,value.mean_ms/maxMean*100))}%`}}/>}</div></th><td>{formatDuration(value.mean_ms)}</td><td>{formatDuration(value.p50_ms)}</td><td>{formatDuration(value.p95_ms)}</td><td>{value.samples}</td></tr>)}</tbody></table></div> : <p className="obs-empty-inline">No timing samples recorded.</p>}
    </section>
  </div>;
}

function PanelTitle({icon,title,detail}:{icon:string;title:string;detail?:string}) {
  return <div className="obs-panel-title"><h2><Icon name={icon} size={18}/>{title}</h2>{detail && <span>{detail}</span>}</div>;
}
function operationLabel(name:string) {
  return ({rag_assistant_generation:'RAG assistant',deterministic_metric_answer:'Metric answers',semantic_feature_extraction:'Semantic analysis',diagnostic_generation:'LLM availability checks',legacy_unclassified:'Unclassified'} as Record<string,string>)[name] ?? friendlyLabel(name);
}

function outcomeLabel(name:string) {
  return ({validated_answer:"Validated response",validation_fallback:"Validation fallback",validation_warning:"Validation warnings",provider_fallback:"Provider fallback",deterministic_answer:"Deterministic answer",diagnostic_passed:"Check passed",diagnostic_failed:"Check failed",diagnostic_response:"Diagnostic response",rejected:"Admission rejected",failed:"Processing failed",cancelled:"Cancelled",unknown:"Outcome not recorded"} as Record<string,string>)[name]??"Outcome not recorded";
}

export function ReliabilityPanels({metrics}:{metrics:CostMetricsResponse}) {
  const health=metrics.analytics?.reliability;
  const outcomes=Object.entries(health?.outcomes??{}).filter(([,value])=>value>0);
  const errors=Object.entries(health?.failure_categories??{}).filter(([,value])=>value>0);
  return <div className="obs-health-grid obs-reliability">
    <section className="observability-panel" aria-label="Response outcomes">
      <PanelTitle icon="shield" title="Response outcomes" detail={health?`${health.classified_operations} classified / ${health.recorded_operations} operations`:"Not recorded"}/>
      {health?<><div className="obs-health-stats"><div><span>Output checks</span><strong>{formatInteger(health.validation_assessed)}</strong></div><div><span>Validation fallbacks</span><strong>{health.validation_assessed?formatInteger(health.validation_fallbacks):"\u2014"}</strong></div><div><span>With warnings</span><strong>{health.validation_assessed?formatInteger(health.validation_warning_operations):"\u2014"}</strong></div></div>
        <div className="obs-outcome-list">{outcomes.map(([name,count])=><div key={name}><span>{outcomeLabel(name)}</span><strong>{formatInteger(count)}</strong></div>)}</div></>:<p className="obs-empty-inline">Outcomes not recorded.</p>}
    </section>
    <section className="observability-panel" aria-label="Operation reliability">
      <PanelTitle icon="target" title="Operation reliability" detail={health?.failure_rate==null?"Not measured":`${(health.failure_rate*100).toFixed(1)}% failed`}/>
      {health?<><div className="obs-health-stats"><div><span>Failed / recorded</span><strong>{health.failed_operations} / {health.recorded_operations}</strong></div><div><span>Completed</span><strong>{formatInteger(health.completed_operations)}</strong></div><div><span>Running</span><strong>{formatInteger(health.running_operations)}</strong></div></div>
        <div className="obs-outcome-list">{errors.map(([name,count])=><div key={name}><span>{friendlyLabel(name)}</span><strong>{formatInteger(count)}</strong></div>)}</div></>:<p className="obs-empty-inline">Reliability not recorded.</p>}
    </section>
  </div>;
}

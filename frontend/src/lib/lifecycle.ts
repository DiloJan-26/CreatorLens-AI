import type { AnalysisLifecycle, IngestionJobStatus, TerminalReason, WorkspaceProject } from "@/types/project";
import { ApiError } from "./auth-transport";

const stages: Record<IngestionJobStatus, string> = {
  PENDING: "Queued",
  EXTRACTING_METADATA: "Reading public metrics",
  EXTRACTING_TRANSCRIPT: "Reading transcripts",
  CHUNKING: "Preparing evidence",
  EMBEDDING: "Preparing the search index",
  INDEXING: "Verifying the search index",
  READY: "Analysis ready",
  PARTIAL_READY: "Analysis ready with limitations",
  FAILED: "Analysis interrupted",
};

export function isTerminal(status?: IngestionJobStatus | null) {
  return status === "READY" || status === "PARTIAL_READY" || status === "FAILED";
}

export function isKnownJobStatus(status: unknown): status is IngestionJobStatus {
  return typeof status === "string" && Object.prototype.hasOwnProperty.call(stages, status);
}

export function lifecycleLabel(status?: IngestionJobStatus | null, reason?: TerminalReason | null, code?: string | null) {
  if (status === "FAILED") {
    if (reason === "cancelled" || code === "ANALYSIS_CANCELLED") return "Analysis cancelled";
    if (reason === "expired" || code === "QUEUE_EXPIRED" || code === "EXECUTION_EXPIRED") return "Analysis expired";
  }
  return isKnownJobStatus(status) ? stages[status] : "Execution status unverified";
}

export function analysisKey(project: WorkspaceProject) {
  return project.analysis?.reservation_id ?? project.project_id;
}

export function appendWorkspacePage(existing: WorkspaceProject[], page: WorkspaceProject[]) {
  return Array.from(new Map([...existing, ...page].map(row => [analysisKey(row), row])).values());
}

export function creditLabel(analysis: AnalysisLifecycle) {
  if (analysis.reconciliation_required) return "Credit held for review";
  if (analysis.credit_disposition === "held") return "Credit reserved";
  return analysis.credit_disposition === "consumed" ? "Credit used" : "Credit released";
}

export function retryAfterMs(value: string | null, now = Date.now()) {
  if (!value) return null;
  const normalized = value.trim();
  if (/^\d+$/.test(normalized)) {
    const milliseconds = Number(normalized) * 1000;
    return Number.isFinite(milliseconds) ? milliseconds : null;
  }
  const date = Date.parse(normalized);
  return Number.isFinite(date) ? Math.max(0, date - now) : null;
}

export function describeApiError(error: unknown, fallback: string) {
  if (!(error instanceof ApiError)) return fallback;
  const identity = [error.reference && `Reference ${error.reference}`, error.code].filter(Boolean).join(" · ");
  const delay = retryAfterMs(error.retryAfter);
  return [error.message, identity && `(${identity})`, delay !== null && delay > 0 &&
    `Try again in ${Math.ceil(delay / 1000)} seconds.`].filter(Boolean).join(" ");
}

export function isAmbiguousMutation(error: unknown) {
  return !(error instanceof ApiError) || error.status === 0 || error.status === 408 || error.status >= 500;
}

export function timedSignal(signal: AbortSignal, milliseconds = 20000) {
  return AbortSignal.any([signal, AbortSignal.timeout(milliseconds)]);
}

import { authorizedHeaders,ApiError,sessionExpired } from "./auth-transport";
import { getComparisonObjective } from "./app-session";
import type { ComparisonObjective, SemanticAnalysis, ProviderStatus } from "@/types/project";
import type {
  EvidenceChunkListResponse,
  ChatCitation,
  ChatHistoryResponse,
  ChatStreamRequest,
  ChatTrace,
  ContentPlatform,
  ContentSlot,
  CreatorInsightSummaryResponse,
  HealthResponse,
  IngestionStartResponse,
  IngestionStatusResponse,
  IndexProjectResponse,
  LlmGenerationTestResponse,
  LlmHealthResponse,
  MetadataAvailabilityResponse,
  MetricSummaryResponse,
  ProjectCreateRequest,
  ProjectCreateResponse,
  ProjectDetailResponse,
  RetrieveProjectChunksRequest,
  RetrieveResponse,
  SaveVerifiedMetricsResponse,
  StructuredAnswerPayload,
  TranscriptPreviewResponse,
  VerifiedMetricInput,
} from "@/types/project";
import type {
  EvaluationDatasetSummary,
  EvaluationRunDetail,
  EvaluationRunSummary,
} from "@/types/evaluation";
import type { CostMetricsResponse } from "@/types/cost";

const API_BASE_URL =
  process.env.NEXT_PUBLIC_API_BASE_URL ?? (process.env.NODE_ENV === "production" ? "" : "http://localhost:8000");

if (API_BASE_URL) {
  const url = new URL(API_BASE_URL);
  if (url.username || url.password || url.search || url.hash || url.pathname !== "/" ||
      url.protocol !== "https:" && !(process.env.NODE_ENV !== "production" && ["localhost", "127.0.0.1"].includes(url.hostname))) {
    throw new Error("Authenticated clients require an exact trusted API origin.");
  }
}

export async function checkBackend(): Promise<HealthResponse> {
  return request<HealthResponse>("/health");
}

export async function getEvaluationDatasets(): Promise<
  EvaluationDatasetSummary[]
> {
  return request<EvaluationDatasetSummary[]>("/api/evaluations/datasets");
}

export async function getEvaluationRuns(
  limit = 20,
): Promise<EvaluationRunSummary[]> {
  const params = new URLSearchParams({ limit: String(limit) });
  return request<EvaluationRunSummary[]>(
    `/api/evaluations/runs?${params.toString()}`,
  );
}

export async function getEvaluationRun(
  runId: string,
): Promise<EvaluationRunDetail> {
  return request<EvaluationRunDetail>(
    `/api/evaluations/runs/${encodeURIComponent(runId)}`,
  );
}

export async function getCostMetrics(
  projectId?: string | null,
  limit = 50,
  operationType?: import("@/types/cost").OperationType | null,
): Promise<CostMetricsResponse> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (operationType) params.set("operation_type", operationType);

  if (projectId) {
    params.set("project_id", projectId);
  }

  return request<CostMetricsResponse>(
    `/api/metrics/cost?${params.toString()}`,
  );
}

export async function checkLlmHealth(): Promise<LlmHealthResponse> {
  return request<LlmHealthResponse>("/health/llm");
}

export async function testLlmGeneration(
  prompt = "Reply with exactly: CreatorLens AI reasoning is active.",
): Promise<LlmGenerationTestResponse> {
  return request<LlmGenerationTestResponse>("/health/llm/test", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ prompt }),
  });
}

export async function createProject(
  payload: ProjectCreateRequest,
): Promise<ProjectCreateResponse> {
  return request<ProjectCreateResponse>("/api/projects", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
    },
    body: JSON.stringify(payload),
  });
}

export async function startProjectIngestion(
  projectId: string,
  init?: Pick<RequestInit, "signal">,
): Promise<IngestionStartResponse> {
  return request<IngestionStartResponse>(`/api/projects/${projectId}/ingest`, {
    method: "POST",
    headers: {"Idempotency-Key": `ingest-${projectId}`},
    ...init,
  });
}

export async function getProjectIngestionStatus(
  projectId: string,
  jobId?: string | null,
  init?: Pick<RequestInit, "signal">,
): Promise<IngestionStatusResponse> {
  const params = new URLSearchParams();

  if (jobId) {
    params.set("job_id", jobId);
  }

  const query = params.size > 0 ? `?${params.toString()}` : "";
  return request<IngestionStatusResponse>(
    `/api/projects/${projectId}/status${query}`,
    init,
  );
}

export async function extractProject(
  projectId: string,
): Promise<ProjectDetailResponse> {
  return request<ProjectDetailResponse>(`/api/projects/${projectId}/extract`, {
    method: "POST",
  });
}

export async function getProject(
  projectId: string,
): Promise<ProjectDetailResponse> {
  return request<ProjectDetailResponse>(`/api/projects/${projectId}`);
}

export async function getTranscriptPreview(
  projectId: string,
  options: {
    slot?: ContentSlot | null;
    platform?: ContentPlatform | null;
  },
  limit = 5,
): Promise<TranscriptPreviewResponse> {
  const params = new URLSearchParams({ limit: String(limit) });

  if (options.slot) {
    params.set("slot", options.slot);
  }

  if (options.platform) {
    params.set("platform", options.platform);
  }

  return request<TranscriptPreviewResponse>(
    `/api/projects/${projectId}/transcripts?${params.toString()}`,
  );
}

export async function getMetadataAvailability(
  projectId: string,
): Promise<MetadataAvailabilityResponse> {
  return request<MetadataAvailabilityResponse>(
    `/api/projects/${projectId}/metadata-availability`,
  );
}

export async function getCreatorInsightSummary(
  projectId: string,
  objective: ComparisonObjective = getComparisonObjective(projectId),
): Promise<CreatorInsightSummaryResponse> {
  return request<CreatorInsightSummaryResponse>(
    `/api/projects/${projectId}/insights/summary?objective=${encodeURIComponent(objective)}`,
  );
}

export async function indexProject(
  projectId: string,
): Promise<IndexProjectResponse> {
  return request<IndexProjectResponse>(`/api/projects/${projectId}/index`, {
    method: "POST",
  });
}

export async function getProjectEvidenceChunks(projectId: string, signal?: AbortSignal): Promise<EvidenceChunkListResponse> {
  return request<EvidenceChunkListResponse>(`/api/projects/${encodeURIComponent(projectId)}/chunks`, { signal });
}

export async function retrieveProjectChunks(
  projectId: string,
  payload: RetrieveProjectChunksRequest,
  signal?: AbortSignal,
): Promise<RetrieveResponse> {
  return request<RetrieveResponse>(`/api/projects/${projectId}/retrieve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal,
  });
}

export async function getMetricSources(
  projectId: string,
): Promise<MetricSummaryResponse> {
  return request<MetricSummaryResponse>(
    `/api/projects/${projectId}/metrics/sources`,
  );
}

export async function saveVerifiedMetrics(
  projectId: string,
  payload: VerifiedMetricInput,
): Promise<SaveVerifiedMetricsResponse> {
  return request<SaveVerifiedMetricsResponse>(
    `/api/projects/${projectId}/metrics/verify`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload),
    },
  );
}

export async function getChatHistory(
  projectId: string,
  sessionId: string,
): Promise<ChatHistoryResponse> {
  return request<ChatHistoryResponse>(
    `/api/projects/${projectId}/chat/sessions/${sessionId}`,
  );
}

type StreamChatHandlers = {
  onSession?: (sessionId: string) => void;
  onToken?: (text: string) => void;
  onCitations?: (citations: ChatCitation[]) => void;
  onTrace?: (trace: ChatTrace) => void;
  onStructuredAnswer?: (payload: StructuredAnswerPayload) => void;
  onDone?: () => void;
  onError?: (error: ApiError) => void;
};

type ParsedSseEvent = {
  event: string;
  data: unknown;
};

export async function streamChatResponse(
  projectId: string,
  payload: ChatStreamRequest,
  handlers: StreamChatHandlers,
): Promise<void> {
  const response = await authenticatedFetch(
    `${API_BASE_URL}/api/projects/${projectId}/chat/stream`,
    {
      method: "POST",
      cache: "no-store",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload),
    },
  );

  if (!response.ok) {
    throw await parseApiError(response);
  }

  if (!response.body) {
    throw new Error("Chat stream was not available.");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let terminal = false;

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (terminal) continue;

      const parsed = parseSseBuffer(buffer + decoder.decode(value, { stream: true }));
      buffer = parsed.remaining;
      for (const event of parsed.events) {
        handleStreamEvent(event, handlers);
        terminal = event.event === "done" || event.event === "error";
        if (terminal) break;
      }
    }
  } catch (error) {
    if (!terminal) throw error;
  } finally {
    reader.releaseLock();
  }

  if (!terminal) {
    handlers.onError?.(new ApiError(0, "The response ended before completion. Review the partial answer or retry.",
                                   null, "STREAM_INTERRUPTED"));
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await authenticatedFetch(`${API_BASE_URL}${path}`, {
    cache: "no-store",
    ...init,
  });

  if (!response.ok) {
    if (typeof window!=="undefined" && [403,503].includes(response.status) &&
        (path.startsWith("/api/evaluations/") || path.startsWith("/api/metrics/cost"))) {
      window.dispatchEvent(new Event("creatorlens_engineering_denied"));
    }
    throw await parseApiError(response);
  }

  return (await response.json()) as T;
}

async function parseApiError(response: Response): Promise<ApiError> {
  const data: unknown = await response.json().catch(() => null);
  return new ApiError(
    response.status,
    extractDetail(data) ?? `Service returned HTTP ${response.status}`,
    response.headers.get("Retry-After"),
    diagnosticValue(objectValue(data, "detail"), "code") ?? diagnosticValue(data, "code"),
    diagnosticValue(data, "reference"),
  );
}

function diagnosticValue(data: unknown, key: string): string | null {
  const value = objectValue(data, key);
  return typeof value === "string" && /^[a-zA-Z0-9_-]{1,64}$/.test(value) ? value : null;
}

function extractDetail(data: unknown): string | null {
  if (!data || typeof data !== "object") {
    return null;
  }

  if ("message" in data && typeof data.message === "string") {
    return data.message;
  }

  if ("detail" in data && typeof data.detail === "string") {
    return data.detail;
  }

  if ("detail" in data && Array.isArray(data.detail)) {
    const messages = data.detail
      .map((item) => {
        if (
          item &&
          typeof item === "object" &&
          "msg" in item &&
          typeof item.msg === "string"
        ) {
          return item.msg;
        }

        return null;
      })
      .filter(Boolean);

    return messages.length > 0 ? messages.join(" ") : null;
  }

  if ("detail" in data && data.detail && typeof data.detail === "object") return extractDetail(data.detail);
  return null;
}

function parseSseBuffer(buffer: string): {
  events: ParsedSseEvent[];
  remaining: string;
} {
  const normalized = buffer.replace(/\r\n/g, "\n");
  const parts = normalized.split("\n\n");
  const remaining = parts.pop() ?? "";
  const events = parts
    .map(parseSseEvent)
    .filter((event): event is ParsedSseEvent => event !== null);

  return {
    events,
    remaining,
  };
}

function parseSseEvent(rawEvent: string): ParsedSseEvent | null {
  const lines = rawEvent.split("\n");
  let eventName = "message";
  const dataLines: string[] = [];

  for (const line of lines) {
    if (line.startsWith("event:")) {
      eventName = line.slice("event:".length).trim();
      continue;
    }

    if (line.startsWith("data:")) {
      dataLines.push(line.slice("data:".length).trimStart());
    }
  }

  if (dataLines.length === 0) {
    return null;
  }

  try {
    return {
      event: eventName,
      data: JSON.parse(dataLines.join("\n")) as unknown,
    };
  } catch {
    return {
      event: "error",
      data: {
        message: "Could not parse chat stream event.",
      },
    };
  }
}

function handleStreamEvent(
  event: ParsedSseEvent,
  handlers: StreamChatHandlers,
) {
  const data = event.data;

  if (event.event === "token") {
    const text = objectValue(data, "text");

    if (typeof text === "string") {
      handlers.onToken?.(text);
    }

    return;
  }

  if (event.event === "citations") {
    const citations = objectValue(data, "citations");

    if (Array.isArray(citations)) {
      handlers.onCitations?.(citations as ChatCitation[]);
    }

    return;
  }

  if (event.event === "trace") {
    if (isChatTrace(data)) {
      handlers.onTrace?.(data);
    }

    return;
  }

  if (event.event === "structured_answer") {
    if (isStructuredAnswerPayload(data)) {
      handlers.onStructuredAnswer?.(data);
    }

    return;
  }

  if (event.event === "done") {
    const sessionId = objectValue(data, "session_id");

    const status = objectValue(data, "status");
    const hasSession = typeof sessionId === "string" && sessionId.length > 0;
    if (status === "complete" || (status === undefined && hasSession)) {
      if (hasSession) handlers.onSession?.(sessionId);
      handlers.onDone?.();
    } else {
      handlers.onError?.(new ApiError(0, "The response ended before completion.", null, "STREAM_INTERRUPTED"));
    }
    return;
  }

  if (event.event === "error") {
    const message = objectValue(data, "message");
    const status = objectValue(data, "status");
    const retry = objectValue(data, "retry_after");
    handlers.onError?.(new ApiError(
      typeof status === "number" && Number.isInteger(status) && status >= 400 && status <= 599 ? status : 0,
      typeof message === "string" && message ? message : "Could not stream chat response.",
      typeof retry === "string" && /^\d{1,9}$/.test(retry) ? retry : null,
      diagnosticValue(data, "code"),
      diagnosticValue(data, "reference"),
    ));
  }
}

function isChatTrace(data: unknown): data is ChatTrace {
  if (!data || typeof data !== "object") {
    return false;
  }

  const trace = data as Record<string, unknown>;
  return typeof trace.mode === "string" && typeof trace.model === "string";
}

function isStructuredAnswerPayload(
  data: unknown,
): data is StructuredAnswerPayload {
  if (!isRecord(data)) {
    return false;
  }

  const answer = data.answer;
  const prompt = data.prompt;

  if (!isRecord(answer) || !isRecord(prompt)) {
    return false;
  }

  if (
    typeof prompt.name !== "string" ||
    typeof prompt.version !== "string" ||
    typeof data.fallback_used !== "boolean" ||
    !isStringArray(data.warnings) ||
    !Array.isArray(answer.evidence) ||
    !isStringArray(answer.limitations)
  ) {
    return false;
  }

  if (answer.answer_type === "metric") {
    return typeof answer.summary === "string" && Array.isArray(answer.metrics);
  }

  if (answer.answer_type === "comparison") {
    return (
      typeof answer.winner === "string" &&
      typeof answer.confidence === "number" &&
      isStringArray(answer.key_reasons) &&
      Array.isArray(answer.recommendations)
    );
  }

  return (
    answer.answer_type === "recommendation" &&
    typeof answer.summary === "string" &&
    Array.isArray(answer.recommendations)
  );
}

function objectValue(data: unknown, key: string): unknown {
  if (!data || typeof data !== "object") {
    return null;
  }

  return (data as Record<string, unknown>)[key];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function isStringArray(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === "string");
}


export function getProviderStatus() {
  return request<ProviderStatus>("/api/providers/status");
}
export function getSemanticAnalysis(projectId: string, slot: ContentSlot, signal?: AbortSignal) {
  return request<SemanticAnalysis>(`/api/projects/${encodeURIComponent(projectId)}/semantic/${slot}`, { signal });
}
export function requestSemanticAnalysis(projectId: string, slot: ContentSlot, retry: boolean) {
  return request<SemanticAnalysis>(`/api/projects/${encodeURIComponent(projectId)}/semantic/${slot}?allow_inference=true&retry_failed=${retry}`, { method: "POST" });
}

async function authenticatedFetch(input:RequestInfo|URL, init?:RequestInit) {
  const response=await fetch(input,{...init,headers:await authorizedHeaders(init?.headers),cache:"no-store",redirect:"error"});
  if(response.status===401) sessionExpired();
  if(response.status===403 && typeof window!=="undefined") {
    const body=await response.clone().json().catch(()=>null);
    if(body?.detail?.code==="analysis_limit_reached")window.dispatchEvent(new Event("creatorlens_quota_exhausted"));
  }
  return response;
}
export type AccountUsage={granted:number;completed:number;reserved:number;available:number};
export type Account={id:string;email:string|null;display_name:string|null;avatar_url?:string|null;role:string;plan:string;usage:AccountUsage};
export function getAccount(){return request<Account>("/api/account");}
export function getAccountUsage(){return request<{balance:AccountUsage;events:{kind:string;reference_id:string;created_at:string}[];analyses:{id:string;project_id:string;state:string;completion_mode:string|null}[]}>("/api/account/usage");}
export function listOwnedProjects(){return request<{projects: import("@/types/project").ProjectRecord[]}>("/api/projects");}
export function revokeApplicationSession(){return request("/api/account/logout",{method:"POST"});}
export function completeAnalysis(projectId:string,metricsOnly:boolean){return request(`/api/projects/${encodeURIComponent(projectId)}/complete`,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({metrics_only:metricsOnly})});}
export function getProjectUsage(projectId:string){return request<{analysis_state:string;completion_mode:string|null;assistant_remaining:number;semantic_remaining:Record<string,number>}>(`/api/projects/${encodeURIComponent(projectId)}/usage`);}


export type EngineeringAccess = {configured:boolean;unlocked:boolean;expires_in:number;duration_seconds:number};
export function getEngineeringAccess(){return request<EngineeringAccess>("/api/engineering/access");}
export function unlockEngineering(accessKey:string){return request<EngineeringAccess>("/api/engineering/unlock",{
  method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({access_key:accessKey}),
});}
export function lockEngineering(){return request<EngineeringAccess>("/api/engineering/lock",{method:"POST"});}


export type LlmAvailability = {
  status: "reachable" | "blocked" | "failed";
  reason: string;
  message: string;
  provider: string;
  model: string;
  checked_at: string;
  provider_invocation_count: number;
  retry_after_seconds: number;
};
export function checkEngineeringLlm(projectId: string) {
  return request<LlmAvailability>("/api/engineering/llm-check", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({project_id: projectId}),
  });
}

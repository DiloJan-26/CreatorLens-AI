"use client";

const PROJECT_CHANGED_EVENT = "creatorlens_project_changed";
const ACTIVE_PROJECT_STORAGE_KEY = "creatorlens_active_project_id";

let activeProjectId: string | null = null;
const chatSessionIds = new Map<string, string>();
const chatDrafts = new Map<string, string>();
const comparisonObjectives = new Map<string, string>();

function activeProjectKey() {
  const owner = readSession("creatorlens_account");
  return owner ? `${ACTIVE_PROJECT_STORAGE_KEY}_${owner}` : ACTIVE_PROJECT_STORAGE_KEY;
}

export function getActiveProjectId(): string | null {
  if (!activeProjectId && typeof window !== "undefined") {
    try { activeProjectId = window.localStorage.getItem(activeProjectKey()); } catch {}
  }

  return activeProjectId;
}

export function setActiveProjectId(projectId: string) {
  activeProjectId = projectId;
  try { window.localStorage.setItem(activeProjectKey(), projectId); } catch {}
  dispatchProjectChanged();
}

export function clearActiveProjectId() {
  activeProjectId = null;
  try { window.localStorage.removeItem(activeProjectKey()); } catch {}
  chatSessionIds.clear();
  chatDrafts.clear();
  dispatchProjectChanged();
}

export function subscribeToActiveProject(
  callback: (projectId: string | null) => void,
): () => void {
  function handleProjectChanged() {
    callback(activeProjectId);
  }

  window.addEventListener(PROJECT_CHANGED_EVENT, handleProjectChanged);

  return () => {
    window.removeEventListener(PROJECT_CHANGED_EVENT, handleProjectChanged);
  };
}

export function getChatSessionId(projectId: string): string | null {
  return chatSessionIds.get(projectId) ?? readSession(`creatorlens_chat_${projectId}`);
}

export function setChatSessionId(projectId: string, sessionId: string) {
  chatSessionIds.set(projectId, sessionId);
  try { window.sessionStorage.setItem(`creatorlens_chat_${projectId}`, sessionId); } catch {}
}

export function clearChatSessionId(projectId: string) {
  chatSessionIds.delete(projectId);
  try { window.sessionStorage.removeItem(`creatorlens_chat_${projectId}`); } catch {}
}

export type PendingChatSubmission = { message: string; session_id: string; submission_id: string };

function pendingChatKey(projectId: string) {
  return `creatorlens_chat_pending_${readSession("creatorlens_account") ?? "workspace"}_${projectId}`;
}

export function getPendingChatSubmission(projectId: string): PendingChatSubmission | null {
  try {
    const pending = JSON.parse(readSession(pendingChatKey(projectId)) ?? "null");
    if (typeof pending?.message === "string" && typeof pending.session_id === "string"
        && typeof pending.submission_id === "string") return pending;
  } catch {}
  return null;
}

export function setPendingChatSubmission(projectId: string, pending: PendingChatSubmission | null) {
  try {
    const key = pendingChatKey(projectId);
    if (pending) sessionStorage.setItem(key, JSON.stringify(pending));
    else sessionStorage.removeItem(key);
  } catch {}
}

export function getChatDraft(projectId: string): string {
  return chatDrafts.get(projectId) ?? "";
}

export function setChatDraft(projectId: string, draft: string) {
  if (!draft.trim()) {
    chatDrafts.delete(projectId);
    return;
  }

  chatDrafts.set(projectId, draft);
}

function dispatchProjectChanged() {
  window.dispatchEvent(
    new CustomEvent(PROJECT_CHANGED_EVENT, {
      detail: {
        projectId: activeProjectId,
      },
    }),
  );
}


function readSession(key: string): string | null {
  try { return typeof window === "undefined" ? null : window.sessionStorage.getItem(key); } catch { return null; }
}
export function getComparisonObjective(projectId: string): import("@/types/project").ComparisonObjective {
  const value = comparisonObjectives.get(projectId) ?? readSession(`creatorlens_objective_${projectId}`);
  return value === "reach" || value === "engagement" || value === "creative_quality" ? value : "reach";
}
export function setComparisonObjective(projectId: string, objective: import("@/types/project").ComparisonObjective) {
  comparisonObjectives.set(projectId, objective);
  try { window.sessionStorage.setItem(`creatorlens_objective_${projectId}`, objective); } catch {}
  window.dispatchEvent(new CustomEvent("creatorlens_objective_changed", { detail: { projectId, objective } }));
}

export function clearAccountWorkspace() {
  intentMemory.clear();
  activeProjectId=null;chatSessionIds.clear();chatDrafts.clear();comparisonObjectives.clear();
  if(typeof window!=="undefined") {
    for(const storage of [window.localStorage,window.sessionStorage]) {
      for(let i=storage.length-1;i>=0;i--) { const key=storage.key(i);if(key?.startsWith("creatorlens_")) storage.removeItem(key); }
    }
    dispatchProjectChanged();
  }
}

type AdmissionIntent = { phase: "creating" | "admitting"; projectId: string | null };
const intentMemory = new Map<string, AdmissionIntent>();

export function readAdmissionIntent(owner: string): AdmissionIntent | null {
  const value = readSession(`creatorlens_admission_${owner}`);
  if (!value) return intentMemory.get(owner) ?? null;
  try {
    const data: unknown = JSON.parse(value);
    if (data && typeof data === "object" && "phase" in data && "projectId" in data) {
      if (data.phase === "creating" && data.projectId === null) return { phase: data.phase, projectId: null };
      if (data.phase === "admitting" && typeof data.projectId === "string" && data.projectId) {
        return { phase: data.phase, projectId: data.projectId };
      }
    }
  } catch {}
  return null;
}

export function saveAdmissionIntent(owner: string, value: AdmissionIntent | null) {
  const key = `creatorlens_admission_${owner}`;
  if (value) intentMemory.set(owner, value);
  else intentMemory.delete(owner);
  try {
    if (value) sessionStorage.setItem(key, JSON.stringify(value));
    else sessionStorage.removeItem(key);
  } catch {}
}

export function getRememberedJob(owner: string, project: string) {
  return readSession(`creatorlens_job_${owner}_${project}`);
}

export function rememberJob(owner: string, project: string, job: string) {
  try { sessionStorage.setItem(`creatorlens_job_${owner}_${project}`, job); } catch {}
}

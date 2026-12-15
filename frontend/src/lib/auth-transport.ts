import { browserAuth } from "@/lib/supabase/browser";
import { clearAccountWorkspace } from "./app-session";
import { isInvalidSession } from "./auth-failure";
export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public retryAfter: string | null = null,
    public code: string | null = null,
    public reference: string | null = null,
  ) {
    super(message);
  }
}
let sessionRevision = 0;
let observedToken: string | null = null;

export function observeSession(token: string | null) {
  if (token !== observedToken) {
    observedToken = token;
    sessionRevision++;
  }
}

export function invalidateSessionRequests() {
  sessionRevision++;
  observedToken = null;
}

export function obsoleteRequest() {
  return new DOMException("The session or request changed.", "AbortError");
}

export function withAbort<T>(promise: Promise<T>, signal?: AbortSignal): Promise<T> {
  if (!signal) return promise;
  return new Promise((resolve, reject) => {
    const abort = () => reject(signal.reason);
    if (signal.aborted) abort();
    else signal.addEventListener("abort", abort, { once: true });
    promise.then(
      value => { signal.removeEventListener("abort", abort); resolve(value); },
      error => { signal.removeEventListener("abort", abort); reject(error); },
    );
  });
}

export async function authorizedRequest(init?: HeadersInit, signal?: AbortSignal) {
  signal?.throwIfAborted();
  const initialRevision = sessionRevision;
  let result: Awaited<ReturnType<ReturnType<typeof browserAuth>["auth"]["getSession"]>>;
  try {
    result = await withAbort(browserAuth().auth.getSession(), signal);
  } catch (error) {
    signal?.throwIfAborted();
    if (initialRevision !== sessionRevision) throw obsoleteRequest();
    if (isInvalidSession(error)) {
      sessionExpired();
      throw new ApiError(401, "Sign in with Google to continue.");
    }
    throw new ApiError(503, "Sign-in verification is temporarily unavailable.");
  }
  const { data, error } = result;
  const token = data.session?.access_token;
  if (initialRevision !== sessionRevision && (!token || token !== observedToken)) throw obsoleteRequest();
  if (error && !isInvalidSession(error)) throw new ApiError(503, "Sign-in verification is temporarily unavailable.");
  if (error || !token) {
    sessionExpired();
    throw new ApiError(401, "Sign in with Google to continue.");
  }
  observeSession(token);
  const revision = sessionRevision;
  const headers = new Headers(init);
  headers.set("Authorization", `Bearer ${token}`);
  return { headers, isCurrent: () => revision === sessionRevision };
}

export async function authorizedHeaders(init?: HeadersInit) {
  return (await authorizedRequest(init)).headers;
}
export function sessionExpired() {
  invalidateSessionRequests();
  clearAccountWorkspace();
  if(typeof window!=="undefined") window.dispatchEvent(new Event("creatorlens_session_expired"));
}

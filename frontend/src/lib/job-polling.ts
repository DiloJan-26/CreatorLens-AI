import type { IngestionStatusResponse } from "@/types/project";
import { ApiError } from "./auth-transport";
import { isKnownJobStatus, isTerminal, retryAfterMs } from "./lifecycle";

export type JobTarget = { projectId: string; jobId: string };

export function watchJob({
  target, load, signal, interval, failureLimit, onStatus, onFailure,
}: {
  target: JobTarget;
  load: () => Promise<IngestionStatusResponse>;
  signal: AbortSignal;
  interval: number;
  failureLimit: number;
  onStatus: (value: IngestionStatusResponse) => void;
  onFailure: (error: unknown) => void;
}) {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let failures = 0;
  function stop() {
    clearTimeout(timer);
    signal.removeEventListener("abort", stop);
  }
  async function poll() {
    if (signal.aborted) return;
    try {
      const status = await load();
      if (signal.aborted) return;
      if (status.project_id !== target.projectId || status.job_id !== target.jobId) {
        stop();
        onFailure(new ApiError(0, "The status response did not match this analysis.", null, "JOB_ID_MISMATCH"));
        return;
      }
      if (!isKnownJobStatus(status.status)) {
        stop();
        onFailure(new ApiError(0, "Execution status is unverified.", null, "JOB_STATUS_UNVERIFIED"));
        return;
      }
      failures = 0;
      onStatus(status);
      if (isTerminal(status.status) || signal.aborted) stop();
      else timer = setTimeout(poll, interval);
    } catch (error) {
      if (signal.aborted) return;
      failures++;
      const hint = error instanceof ApiError ? retryAfterMs(error.retryAfter) : null;
      const permanent = error instanceof ApiError && error.status >= 400 && error.status < 500 &&
        error.status !== 408 && error.status !== 429;
      if (permanent || failures >= failureLimit || (hint ?? 0) > 60000) {
        stop();
        onFailure(error);
        return;
      }
      timer = setTimeout(poll, Math.max(hint ?? 0, Math.min(interval * 2 ** (failures - 1), 60000)));
    }
  }
  signal.addEventListener("abort", stop, { once: true });
  void poll();
}

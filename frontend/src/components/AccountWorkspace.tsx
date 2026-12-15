"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useAccount } from "./AccountProvider";
import { Dialog, EmptyState, Icon, Notice, PageHeading } from "./ui";
import { PlatformIcon } from "./PlatformIcon";
import { cancelAnalysis, getProjectIngestionStatus, listOwnedProjects, setAnalysisVisibility, type Account } from "@/lib/api";
import { rememberJob, setActiveProjectId } from "@/lib/app-session";
import { analysisKey, appendWorkspacePage, creditLabel, describeApiError, isKnownJobStatus, isTerminal, lifecycleLabel, timedSignal } from "@/lib/lifecycle";
import type { AnalysisLifecycle, WorkspaceProject, WorkspaceVisibility } from "@/types/project";

const PAGE_SIZE = 20;
const VIEWS: { value: WorkspaceVisibility; label: string }[] = [
  { value: "active", label: "Active workspace" },
  { value: "archived", label: "Archived" },
  { value: "history", label: "History" },
];
type Action = { kind: "cancel" | "archive" | "restore"; analysis: AnalysisLifecycle };

export function WorkspaceCreditSummary({ account }: { account: Account | null }) {
  const tiles = [
    { label: "Available", count: account?.usage.available, icon: "compare" },
    { label: "In progress", count: account?.active_executions, icon: "clock" },
    { label: "Credits used", count: account?.usage.completed, icon: "check" },
    { label: "Credits held", count: account?.usage.reserved, icon: "shield" },
  ];
  return <>
    <div className="workspace-usage-grid">{tiles.map(({ label, count, icon }) =>
      <article className="ui-panel usage-tile" key={label}>
        <span className="signal-icon"><Icon name={icon} size={20}/></span>
        <div><p className="muted text-sm">{label}</p><strong>{count ?? "Unavailable"}</strong></div>
      </article>)}</div>
    <div className="workspace-plan-line">
      <span>{account ? `${account.usage.available} of ${account.usage.granted} analyses available` : "Balance unavailable"}</span>
      <span>Free plan | Subscription plans coming soon.</span>
    </div>
    {Boolean(account?.active_executions) && <Notice>An analysis is in progress. Open it below to follow its status.</Notice>}
    {Boolean(account?.unverified_executions) && <Notice>
      {account?.unverified_executions} unverified {account?.unverified_executions === 1 ? "execution" : "executions"}.
      Refresh account balance to check for updates.
    </Notice>}
  </>;
}

export function AccountWorkspace() {
  const { account, refresh, maintain } = useAccount();
  const owner = account?.id;
  const [mode, setMode] = useState<WorkspaceVisibility>("active");
  const [offset, setOffset] = useState(0);
  const [revision, setRevision] = useState(0);
  const [page, setPage] = useState<{ key: string; rows: WorkspaceProject[]; count: number } | null>(null);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState("");
  const [actionError, setActionError] = useState("");
  const [message, setMessage] = useState("");
  const [action, setAction] = useState<Action | null>(null);
  const [pending, setPending] = useState<"refresh" | Action["kind"] | "check" | null>(null);
  const [unverified, setUnverified] = useState<AnalysisLifecycle | null>(null);
  const operation = useRef<AbortController | null>(null);
  const listRequest = useRef<AbortController | null>(null);
  const key = `${owner}:${mode}:${offset}`;
  const current = page?.key === key ? page : null;

  useEffect(() => {
    if (!owner) return;
    const controller = new AbortController();
    listRequest.current = controller;
    const timer = setTimeout(() => {
      setListError("");
      setLoading(true);
      void listOwnedProjects(mode, PAGE_SIZE, offset, timedSignal(controller.signal)).then(({projects}) => {
        if (!controller.signal.aborted) setPage({ key, rows: appendWorkspacePage([], projects), count: projects.length });
      }).catch(error => {
        if (!controller.signal.aborted) setListError(describeApiError(error, "Could not load analyses."));
      }).finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    }, 0);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [owner, mode, offset, revision, key]);

  useEffect(() => () => operation.current?.abort(), [owner]);

  function reload(resetPage = false) {
    listRequest.current?.abort();
    setLoading(true);
    if (resetPage) setOffset(0);
    setRevision(n => n + 1);
  }

  async function verifyJob(analysis: AnalysisLifecycle, signal: AbortSignal, present = true) {
    if (!analysis.job_id) return;
    const job = await getProjectIngestionStatus(analysis.project_id, analysis.job_id, { signal: timedSignal(signal) });
    if (job.project_id !== analysis.project_id || job.job_id !== analysis.job_id || !isKnownJobStatus(job.status)) {
      throw new Error("Unverified status");
    }
    signal.throwIfAborted();
    if (isTerminal(job.status)) {
      setPage(prev => prev && ({ ...prev, rows: prev.rows.map(row => row.analysis?.reservation_id === analysis.reservation_id
        ? { ...row, analysis: {
          ...row.analysis, job_status: job.status, execution_state: "terminal",
          terminal_reason: job.terminal_reason ?? null, error_code: job.error_code ?? null, cancel_eligible: false,
        } } : row) }));
    }
    if (present) setMessage(lifecycleLabel(job.status, job.terminal_reason, job.error_code));
    setUnverified(null);
  }

  async function execute(kind: "refresh" | Action["kind"] | "check", selected?: AnalysisLifecycle) {
    if (!owner || operation.current) return;
    const controller = new AbortController();
    const { signal } = controller;
    operation.current = controller;
    setPending(kind);
    setActionError("");
    setMessage("");
    let visibilityConfirmed = false;
    try {
      if (kind === "refresh") {
        await maintain();
        if (!signal.aborted) reload();
        return;
      }
      if (!selected) return;
      if (kind === "check") {
        await verifyJob(selected, signal);
      } else if (kind === "cancel" && selected.job_id && selected.cancel_eligible) {
        const result = await cancelAnalysis(selected.project_id, selected.job_id, timedSignal(signal, 30000));
        signal.throwIfAborted();
        if (result.project_id !== selected.project_id || result.job_id !== selected.job_id ||
            result.reservation_id !== selected.reservation_id) throw new Error("Mismatched cancellation");
        const label = lifecycleLabel(result.job_status, result.terminal_reason, result.error_code);
        const disposition = result.financial_state_verified ? creditLabel(result) : "Checking the current credit status.";
        setMessage(`${label}. ${result.cancellation_applied ? "" : "The existing outcome was kept. "}${disposition}`);
        listRequest.current?.abort();
        setPage(prev => prev && ({ ...prev, rows: prev.rows.map(row => row.analysis?.reservation_id === result.reservation_id
          ? { ...row, analysis: result.financial_state_verified ? result : {
            ...result, credit_disposition: row.analysis.credit_disposition,
            reconciliation_required: row.analysis.reconciliation_required,
          } } : row) }));
        await verifyJob(result, signal, false).catch(() => {});
      } else if ((kind === "archive" && selected.archive_eligible) || (kind === "restore" && selected.restore_eligible)) {
        const result = await setAnalysisVisibility(selected.project_id, selected.reservation_id, kind, timedSignal(signal));
        signal.throwIfAborted();
        if (result.reservation_id !== selected.reservation_id || result.project_id !== selected.project_id) throw new Error("Mismatched visibility");
        visibilityConfirmed = true;
        setMessage(result.visibility_changed ? kind === "archive" ? "Analysis archived. Its credit status is unchanged."
          : "Analysis restored." : "The requested visibility was already applied.");
        listRequest.current?.abort();
        setPage(prev => prev && ({ ...prev, rows: prev.rows.filter(row => row.analysis?.reservation_id !== result.reservation_id) }));
      }
    } catch (error) {
      if (signal.aborted) return;
      setActionError(describeApiError(error, "The action could not be confirmed. Check the current status."));
      if (kind === "cancel" && selected) {
        setUnverified(selected);
        await verifyJob(selected, signal).catch(() => {});
      }
      if (kind === "refresh") {
        void refresh();
        reload();
      }
    } finally {
      if (!signal.aborted && kind !== "refresh") {
        reload(visibilityConfirmed);
        void refresh();
      }
      if (operation.current === controller) {
        operation.current = null;
        if (!signal.aborted) { setAction(null); setPending(null); }
      }
    }
  }

  function changeMode(value: WorkspaceVisibility) {
    if (value === mode && offset === 0) return;
    listRequest.current?.abort();
    setLoading(true);
    setMode(value);
    setOffset(0);
  }

  return <main className="page-container project-workspace">
    <PageHeading eyebrow="Workspace" title={`Welcome${account?.display_name ? `, ${account.display_name}` : ""}`}
      description="Your comparisons, insights and next creative ideas." icon="home"
      action={<Link className="button-primary" href="/analyze?new=1"><Icon name="compare" size={17}/>Compare two videos</Link>}/>
    <WorkspaceCreditSummary account={account}/>
    <div className="project-section-heading">
      <h2>Analyses</h2>
      <button className="button-quiet" disabled={pending !== null} onClick={()=>void execute("refresh")}>
        <Icon name="refresh" size={15}/>{pending === "refresh" ? "Refreshing account…" : "Refresh account balance"}
      </button>
    </div>
    <nav className="flex flex-wrap items-center gap-2 mb-4" aria-label="Analysis visibility">
      {VIEWS.map(view => <button type="button" key={view.value} className={view.value === mode ? "button-primary" : "button-secondary"}
        aria-pressed={view.value === mode} disabled={pending !== null} onClick={()=>changeMode(view.value)}>{view.label}</button>)}
    </nav>
    {message && <Notice>{message}</Notice>}
    {actionError && <Notice tone="error">{actionError}</Notice>}
    {listError && <Notice tone="error">{listError} <button className="source-link" onClick={()=>reload()}>Reload analyses</button></Notice>}
    {loading && <p role="status" className="notice">Loading analyses…</p>}
    {current && current.rows.length > 0 ? <div className="owned-project-grid">
      {current.rows.map(project => {
        const analysis = project.analysis;
        const status = analysis?.execution_state === "unverified" ? lifecycleLabel()
          : analysis ? lifecycleLabel(analysis.job_status, analysis.terminal_reason, analysis.error_code) : "No analysis recorded";
        const historical = project.is_latest_attempt === false;
        const params = new URLSearchParams({ project: project.project_id });
        if (analysis?.job_id) params.set("job", analysis.job_id);
        if (historical) params.set("history", "1");
        const locked = analysis?.job_id && analysis.job_id === unverified?.job_id;
        return <article className="ui-panel owned-project-card" key={analysisKey(project)}>
          <div className="project-card-top"><span className="platform-label">
            <PlatformIcon platform={project.content_1_platform}/><PlatformIcon platform={project.content_2_platform}/>
          </span><span className="extraction-state">{status}</span></div>
          <h3>Video comparison</h3>
          <p className="muted text-xs">{new Date(project.created_at).toLocaleDateString()}</p>
          {analysis && <p className="muted text-sm">{creditLabel(analysis)}</p>}
          {historical && <p className="muted text-sm">Earlier attempt. Stored project results may come from a different attempt.</p>}
          <ol className="project-video-list">{[project.content_1_url,project.content_2_url].map((url,index)=>
            <li key={index}><span>{index+1}</span><p title={url}>{url.replace(/^https?:\/\/(www\.)?/,"")}</p></li>)}</ol>
          <div className="flex flex-wrap items-center gap-2">
            <Link className="button-secondary" href={`/analyze?${params}`} onClick={()=>{
              setActiveProjectId(project.project_id);
              if (owner && analysis?.job_id && !historical) rememberJob(owner, project.project_id, analysis.job_id);
            }}>Open comparison <Icon name="arrow" size={16}/></Link>
            {analysis?.cancel_eligible && analysis.job_id && !locked && <button className="button-quiet" disabled={pending!==null}
              onClick={()=>setAction({kind:"cancel",analysis})}>Cancel analysis</button>}
            {locked && analysis && <button className="button-quiet" disabled={pending!==null} onClick={()=>void execute("check",analysis)}>Check status</button>}
            {analysis?.archive_eligible && <button className="button-quiet" disabled={pending!==null}
              onClick={()=>setAction({kind:"archive",analysis})}>Archive</button>}
            {analysis?.restore_eligible && <button className="button-quiet" disabled={pending!==null}
              onClick={()=>void execute("restore",analysis)}>{pending === "restore" ? "Restoring…" : "Restore"}</button>}
          </div>
        </article>;
      })}
    </div> : !loading && !listError && <EmptyState title={mode === "archived" ? "No archived analyses" : "No analyses on this page"}>
      {mode === "active" && offset === 0 && <p>Compare two videos to build your private analysis library.</p>}
    </EmptyState>}
    {(offset>0 || current?.count===PAGE_SIZE) && <nav className="flex flex-wrap items-center gap-2 mt-4" aria-label="Analysis pages">
      <button className="button-secondary" disabled={loading || pending!==null || offset===0}
        onClick={()=>{listRequest.current?.abort();setLoading(true);setOffset(value=>Math.max(0,value-PAGE_SIZE));}}>Previous page</button>
      <button className="button-secondary" disabled={loading || pending!==null || current?.count!==PAGE_SIZE}
        onClick={()=>{listRequest.current?.abort();setLoading(true);setOffset(value=>value+PAGE_SIZE);}}>Next page</button>
    </nav>}
    <Dialog open={action!==null} title={action?.kind==="cancel" ? "Cancel this analysis?" : "Archive this analysis?"}
      onClose={()=>{if(!operation.current)setAction(null);}}>
      {action?.kind==="cancel" ? <p>Cancellation prevents further authorized work. Requests already sent to a provider may still finish.
        Cancellation does not guarantee a refund. A credit is released only when the recorded outcome permits it.</p> :
        <p>This hides the attempt and keeps its records and credit obligations. Archiving does not issue a refund. You can restore it from Archived.</p>}
      <div className="flex flex-wrap items-center gap-2 mt-4">
        <button className="button-secondary" disabled={pending!==null} onClick={()=>setAction(null)}>Go back</button>
        <button className="button-primary" disabled={pending!==null || !action}
          onClick={()=>action&&void execute(action.kind,action.analysis)}>
          {pending ? "Working…" : action?.kind==="cancel" ? "Confirm cancellation" : "Confirm archive"}
        </button>
      </div>
    </Dialog>
  </main>;
}

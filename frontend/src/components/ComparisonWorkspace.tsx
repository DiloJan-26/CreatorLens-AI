"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { useAccount } from "./AccountProvider";
import { AnalysisAllowancePanel } from "./AnalysisAllowancePanel";
import { ComparisonHighlights } from "./ExecutiveInsightSnapshot";
import { GoalComparisonPanel } from "./GoalComparisonPanel";
import { ContentCard } from "./ContentCard";
import { CreatorInsightSummaryPanel } from "./CreatorInsightSummaryPanel";
import { IngestionProgressPanel } from "./IngestionProgressPanel";
import { PageHeading, Notice, Icon } from "./ui";
import { EvidenceSystemDetails } from "./EvidenceSystemDetails";
import { VideoUrlForm } from "./VideoUrlForm";
import { createProject, getCreatorInsightSummary, getProject, getProjectIngestionStatus, startProjectIngestion } from "@/lib/api";
import { ApiError } from "@/lib/auth-transport";
import {
  clearActiveProjectId, getActiveProjectId, getRememberedJob, readAdmissionIntent,
  rememberJob, saveAdmissionIntent, setActiveProjectId,
} from "@/lib/app-session";
import { describeApiError, isAmbiguousMutation, isKnownJobStatus, isTerminal, timedSignal } from "@/lib/lifecycle";
import { watchJob } from "@/lib/job-polling";
import { uiConfig } from "@/lib/ui-config";
import type { CreatorInsightSummaryResponse, IngestionStatusResponse, ProjectDetailResponse } from "@/types/project";

export function ComparisonWorkspace() {
  const { account } = useAccount();
  const query = useSearchParams();
  const newComparison = query.get("new") === "1";
  const project = query.get("project");
  const job = query.get("job");
  const historical = query.get("history") === "1";
  if (!account) return null;
  return <Comparison key={JSON.stringify([account.id, project, job, newComparison, historical])}
    owner={account.id} selectedProject={project} selectedJob={job} newComparison={newComparison} historical={historical}/>;
}

function Comparison({ owner, selectedProject, selectedJob, newComparison, historical }: {
  owner: string;
  selectedProject: string | null;
  selectedJob: string | null;
  newComparison: boolean;
  historical: boolean;
}) {
  const { refresh } = useAccount();
  const router = useRouter();
  const [activeTab, setActiveTab] = useState("overview");
  const [content1Url, setContent1Url] = useState("");
  const [content2Url, setContent2Url] = useState("");
  const [projectId, setProjectId] = useState<string | null>(selectedProject);
  const [jobId, setJobId] = useState<string | null>(selectedJob);
  const [initialized, setInitialized] = useState(false);
  const [busy, setBusy] = useState(false);
  const [detail, setDetail] = useState<ProjectDetailResponse | null>(null);
  const [insightSummary, setInsightSummary] = useState<CreatorInsightSummaryResponse | null>(null);
  const [ingestionStatus, setIngestionStatus] = useState<IngestionStatusResponse | null>(null);
  const [statusError, setStatusError] = useState("");
  const [submitError, setSubmitError] = useState("");
  const [resultError, setResultError] = useState("");
  const [revision, setRevision] = useState(0);
  const [resultRevision, setResultRevision] = useState(0);
  const [intent, setIntent] = useState<ReturnType<typeof readAdmissionIntent>>(null);
  const [checkedMissing, setCheckedMissing] = useState(false);
  const [admissionDenied, setAdmissionDenied] = useState<"historical" | "other" | null>(null);
  const [dismissCreation, setDismissCreation] = useState(false);
  const operation = useRef<AbortController | null>(null);
  const terminal = useRef<IngestionStatusResponse | null>(null);

  useEffect(() => {
    const sync = () => {
      const raw = window.location.hash.slice(1);
      if (raw === "chat") { router.replace("/chat"); return; }
      const hash = raw === "transcript" ? "overview" : raw;
      if (raw === "transcript") window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}#overview`);
      setActiveTab(hash === "insights" || hash === "evidence" ? hash : "overview");
    };
    sync();
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, [router]);

  useEffect(() => {
    const timer = setTimeout(() => {
      const pending = readAdmissionIntent(owner);
      const scoped = selectedProject || pending?.projectId || (!newComparison && !pending ? getActiveProjectId() : null);
      setIntent(pending);
      setProjectId(scoped || null);
      setJobId(scoped ? selectedJob || (!historical ? getRememberedJob(owner, scoped) : null) : null);
      if (scoped && !historical) setActiveProjectId(scoped);
      else if (newComparison) clearActiveProjectId();
      setInitialized(true);
    }, 0);
    return () => { clearTimeout(timer); operation.current?.abort(); };
  }, [owner, selectedProject, selectedJob, newComparison, historical]);

  useEffect(() => {
    if (!initialized || !projectId) return;
    const controller = new AbortController();
    const load = async () => {
      setResultError("");
      const results = await Promise.allSettled([
        getProject(projectId, timedSignal(controller.signal)),
        getCreatorInsightSummary(projectId, "reach", timedSignal(controller.signal)),
      ]);
      if (controller.signal.aborted) return;
      const [projectResult, summaryResult] = results;
      if (projectResult.status === "fulfilled" && projectResult.value.project_id === projectId) setDetail(projectResult.value);
      else if (projectResult.status === "rejected") setResultError(describeApiError(projectResult.reason, "Stored project results could not be loaded."));
      if (summaryResult.status === "fulfilled" && summaryResult.value.project_id === projectId) setInsightSummary(summaryResult.value);
      else if (summaryResult.status === "rejected" && projectResult.status === "fulfilled") {
        setResultError(describeApiError(summaryResult.reason, "Insights could not be loaded. Stored public metrics remain available."));
      }
    };
    const timer = setTimeout(()=>void load(),0);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [projectId, initialized, resultRevision]);

  const pendingProject = intent?.phase === "admitting" ? intent.projectId : null;
  const historicalDenialConfirmed = admissionDenied === "historical" && checkedMissing && pendingProject === projectId;
  useEffect(() => {
    if (!initialized || !projectId || (historical && !jobId) ||
        (terminal.current?.job_id === jobId && terminal.current?.project_id === projectId)) return;
    const controller = new AbortController();
    const { signal } = controller;
    let stopAfterTerminal = false;

    function applyStatus(status: IngestionStatusResponse) {
      if (signal.aborted || stopAfterTerminal || terminal.current?.job_id === status.job_id) return;
      setIngestionStatus(status);
      setStatusError("");
      setCheckedMissing(false);
      if (!historical) rememberJob(owner, status.project_id, status.job_id);
      if (!historical && !jobId && readAdmissionIntent(owner)?.projectId === status.project_id) {
        saveAdmissionIntent(owner, null);
        setIntent(null);
        setSubmitError("");
        const query = new URLSearchParams({project:status.project_id,job:status.job_id});
        window.history.replaceState(null, "", `/analyze?${query}${window.location.hash}`);
      }
      if (isTerminal(status.status)) {
        stopAfterTerminal = true;
        terminal.current = status;
        setResultRevision(value => value+1);
        void refresh();
      }
    }

    const timer = setTimeout(() => {
      if (jobId) {
        watchJob({
          target: { projectId, jobId }, signal, interval: uiConfig.pollIntervalMs, failureLimit: uiConfig.pollFailureLimit,
          load: () => getProjectIngestionStatus(projectId, jobId, { signal: timedSignal(signal) }),
          onStatus: applyStatus,
          onFailure: error => setStatusError(describeApiError(error, "Status checks paused. Check the analysis again.")),
        });
      } else {
        void getProjectIngestionStatus(projectId, null, { signal: timedSignal(signal) }).then(status => {
          if (signal.aborted) return;
          if (status.project_id !== projectId) throw new Error("Unexpected project");
          if (!isKnownJobStatus(status.status) || !status.job_id) throw new ApiError(0, "Execution status is unverified.", null, "JOB_STATUS_UNVERIFIED");
          applyStatus(status);
          setJobId(status.job_id);
        }).catch(error => {
          if (signal.aborted) return;
          if (error instanceof ApiError && error.status === 404) {
            setCheckedMissing(true);
            setStatusError(readAdmissionIntent(owner)?.projectId === projectId
              ? "No job is visible yet. You can retry this same admission." : "No execution is recorded for this comparison.");
          } else setStatusError(describeApiError(error, "The analysis status could not be verified."));
        });
      }
    },0);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [projectId, jobId, revision, owner, historical, initialized, refresh]);

  async function submit(retry = false) {
    if (operation.current || !initialized) return;
    const pending = readAdmissionIntent(owner);
    if (retry ? pending?.phase !== "admitting" || !pending.projectId || !checkedMissing || historicalDenialConfirmed : pending !== null) return;
    const controller = new AbortController();
    const { signal } = controller;
    operation.current = controller;
    let admittedProject = pending?.projectId ?? null;
    setBusy(true);
    setSubmitError("");
    setStatusError("");
    setCheckedMissing(false);
    setAdmissionDenied(null);
    try {
      if (!admittedProject) {
        const creating = { phase: "creating" as const, projectId: null };
        saveAdmissionIntent(owner, creating);
        setIntent(creating);
        const created = await createProject({ content_1_url: content1Url, content_2_url: content2Url }, timedSignal(signal));
        signal.throwIfAborted();
        admittedProject = created.project_id;
      }
      const admitting = { phase: "admitting" as const, projectId: admittedProject };
      saveAdmissionIntent(owner, admitting);
      setIntent(admitting);
      setActiveProjectId(admittedProject);
      const started = await startProjectIngestion(admittedProject, { signal: timedSignal(signal, 30000) });
      signal.throwIfAborted();
      if (started.project_id !== admittedProject || !started.job_id) throw new Error("Unexpected admission identity");
      rememberJob(owner, admittedProject, started.job_id);
      saveAdmissionIntent(owner, null);
      setIntent(null);
      setProjectId(admittedProject);
      setJobId(started.job_id);
      window.history.replaceState(null, "", `/analyze?${new URLSearchParams({project:admittedProject,job:started.job_id})}`);
      void refresh();
    } catch (error) {
      if (signal.aborted) return;
      setSubmitError(describeApiError(error, "The request outcome could not be confirmed."));
      if (admittedProject) {
        if (error instanceof ApiError) {
          if (error.status === 409 && error.code === "HISTORICAL_EXTRACTION_REVIEW") setAdmissionDenied("historical");
          else if ([400,403,422,429].includes(error.status)) setAdmissionDenied("other");
        }
        setProjectId(admittedProject);
        setRevision(value=>value+1);
      } else if (!isAmbiguousMutation(error)) {
        saveAdmissionIntent(owner, null);
        setIntent(null);
      }
      void refresh();
    } finally {
      if (operation.current === controller) operation.current = null;
      if (!signal.aborted) setBusy(false);
    }
  }

  const stored = detail?.project_id === projectId ? detail : null;
  const results = Boolean(stored?.content_items.length);
  const status = ingestionStatus?.project_id === projectId ? ingestionStatus : null;
  const completed = status?.status === "READY" || status?.status === "PARTIAL_READY";
  const message = historical || status?.status === "FAILED" || !completed
    ? "Showing stored project results. These may include partial results or evidence from another attempt."
    : "Showing the public metrics and evidence currently stored for this project.";
  const currentUrl = projectId ? `/analyze?${new URLSearchParams({
    project: projectId, ...(jobId ? {job:jobId} : {}), ...(historical ? {history:"1"} : {}),
  })}` : "/analyze";

  return <main className="page-container comparison-workspace">
    <PageHeading eyebrow="Creator workspace" title={results ? "Comparison Result" : "Compare two videos"}
      description={results ? "Inspect the public metrics, creative signals and supporting evidence." : "Bring two public videos. We'll bring the evidence."}
      action={projectId && !busy && !intent ? <Link className="button-secondary" href="/analyze?new=1">
        <Icon name="compare" size={16}/>New comparison</Link> : undefined}/>
    {!initialized && <Notice>Restoring your comparison…</Notice>}
    {initialized && !projectId && !intent && <VideoUrlForm content1Url={content1Url} content2Url={content2Url}
      setContent1Url={setContent1Url} setContent2Url={setContent2Url} onSubmit={()=>void submit()} isSubmitting={busy}/>}
    <div className="analysis-state-region">
      {busy && <Notice>Submitting comparison…</Notice>}
      {submitError && <Notice tone="error">{submitError}</Notice>}
      {intent?.phase === "creating" && !busy && <Notice>
        Project creation could not be confirmed. Check <Link href="/workspace">your workspace</Link> for the comparison.
        The analysis admission was never started from this attempt.
        {dismissCreation ? <button className="button-secondary" onClick={()=>{
          saveAdmissionIntent(owner,null);setIntent(null);setDismissCreation(false);setSubmitError("");
        }}>Clear pending creation</button> : <button className="source-link" onClick={()=>setDismissCreation(true)}>I checked the workspace</button>}
      </Notice>}
      {pendingProject && !busy && <Notice>
        {historicalDenialConfirmed ? "No analysis was started. No analysis credit was reserved." : "An analysis admission needs verification."}
        {!historicalDenialConfirmed && (checkedMissing && pendingProject===projectId ? <button className="button-secondary" onClick={()=>void submit(true)}>Retry same admission</button>
          : <button className="button-secondary" onClick={()=>{
            if(projectId!==pendingProject) router.push(`/analyze?${new URLSearchParams({project:pendingProject})}`);
            else setRevision(value=>value+1);
          }}>Check admission status</button>)}
        {admissionDenied && checkedMissing && pendingProject===projectId && <button className="source-link" onClick={()=>{
          saveAdmissionIntent(owner,null);setIntent(null);setProjectId(null);setJobId(null);
          setDetail(null);setInsightSummary(null);setStatusError("");setSubmitError("");
          clearActiveProjectId();router.replace("/analyze?new=1");
        }}>Start a different comparison</button>}
      </Notice>}
      <IngestionProgressPanel status={status} isPolling={Boolean(jobId && !statusError && !isTerminal(status?.status))}/>
      {statusError && !historicalDenialConfirmed && <Notice tone="error">{statusError} <button className="source-link" onClick={()=>setRevision(value=>value+1)}>Check status</button></Notice>}
      {historical && !jobId && <Notice>Execution status for this historical attempt is unverified.</Notice>}
      {resultError && <Notice tone="error">{resultError} <button className="source-link" onClick={()=>setResultRevision(value=>value+1)}>Reload results</button></Notice>}
      {initialized && projectId && !stored && !resultError && <Notice>Loading stored project data…</Notice>}
      {stored && !results && <Notice>Public metrics and source evidence are unavailable for this comparison so far.</Notice>}
      {status && !isTerminal(status.status) && <p className="muted text-sm">Open <Link href="/workspace">Workspace</Link> for available analysis actions.</p>}
    </div>
    {results && stored && <>
      <Notice>{message}</Notice>
      <nav className="section-tabs" aria-label="Comparison sections">
        {[["overview","Overview"],["insights","Insights"],["evidence","Evidence"]].map(([id,label])=>
          <a key={id} href={`#${id}`} aria-current={activeTab===id?"location":undefined}>{label}</a>)}
        <Link href={`/chat?${new URLSearchParams({project:stored.project_id})}`}>Ask AI</Link>
      </nav>
      <section id="overview" className="section-panel" hidden={activeTab!=="overview"}>
        {insightSummary && <GoalComparisonPanel summary={insightSummary} onChange={activeTab==="overview"?setInsightSummary:undefined} objective="reach"/>}
        <div className="content-pair">
          <ContentCard label="Content 1" item={stored.content_items.find(item=>item.slot==="content_1") ?? null} isPending={Boolean(status && !isTerminal(status.status))}/>
          <ContentCard label="Content 2" item={stored.content_items.find(item=>item.slot==="content_2") ?? null} isPending={Boolean(status && !isTerminal(status.status))}/>
        </div>
        <ComparisonHighlights summary={insightSummary}/>
      </section>
      <section id="insights" className="section-panel" hidden={activeTab!=="insights"}>
        {insightSummary ? <CreatorInsightSummaryPanel projectId={stored.project_id} initialSummary={insightSummary}/>
          : <p className="muted">Insights are currently unavailable.</p>}
        {!historical && <AnalysisAllowancePanel projectId={stored.project_id} jobId={status?.job_id} ready={completed} showResponseCount={false}/>}
      </section>
      {activeTab==="evidence" && <section id="evidence" className="section-panel">
        <EvidenceSystemDetails key={`${stored.project_id}-${resultRevision}`} projectId={stored.project_id} contents={stored.content_items}/>
      </section>}
    </>}
    {!results && activeTab!=="overview" && projectId && <Link href={`${currentUrl}#overview`}>View comparison status</Link>}
  </main>;
}

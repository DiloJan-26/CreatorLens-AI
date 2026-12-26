"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useEffect, useState } from "react";
import { PlatformIcon } from "./PlatformIcon";
import { PageHeading, Notice } from "./ui";
import { CreatorChatPanel } from "./CreatorChatPanel";
import { AnalysisAllowancePanel } from "./AnalysisAllowancePanel";
import { getProject, getProjectEvidenceChunks } from "@/lib/api";
import { getActiveProjectId, setActiveProjectId, subscribeToActiveProject } from "@/lib/app-session";
import { describeApiError, timedSignal } from "@/lib/lifecycle";
import type { ProjectDetailResponse, VectorIndexStatus } from "@/types/project";

export function CreatorChatPage() {
  const explicit = useSearchParams().get("project");
  const [remembered,setRemembered] = useState<string|null>(null);
  const [initialized,setInitialized] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => {
      setRemembered(getActiveProjectId());
      setInitialized(true);
    },0);
    const unsubscribe = subscribeToActiveProject(setRemembered);
    return () => { clearTimeout(timer); unsubscribe(); };
  }, []);
  const project = explicit || remembered;
  return <main className="page-container assistant-page">
    <PageHeading eyebrow="Creator workspace" title="AI Assistant" icon="chat"
      action={<Link className="button-secondary" href={project ? `/analyze?${new URLSearchParams({project})}` : "/analyze"}>View comparison</Link>}/>
    {!initialized ? <Notice>Loading conversation…</Notice> : project ? <ProjectConversation key={project} projectId={project}/> :
      <section className="ui-panel"><h2>Choose a comparison</h2><Link className="button-primary mt-4" href="/workspace">Analyses</Link></section>}
  </main>;
}

function ProjectConversation({projectId}:{projectId:string}) {
  const [detail,setDetail] = useState<ProjectDetailResponse|null>(null);
  const [index,setIndex] = useState<VectorIndexStatus|null>(null);
  const [checking,setChecking] = useState(true);
  const [projectError,setProjectError] = useState("");
  const [indexError,setIndexError] = useState("");
  const [retry,setRetry] = useState(0);
  const [allowanceRevision,setAllowanceRevision] = useState(0);
  const [promptsRemaining,setPromptsRemaining] = useState<number|null>(null);
  useEffect(() => {
    const controller = new AbortController();
    const timer = setTimeout(() => {
      setChecking(true);
      setIndex(null);
      setProjectError("");
      setIndexError("");
      void getProject(projectId,timedSignal(controller.signal)).then(project=>{
        if (controller.signal.aborted) return;
        if(project.project_id!==projectId)throw new Error("Unexpected project");
        setDetail(project);
        setActiveProjectId(projectId);
        return getProjectEvidenceChunks(projectId,timedSignal(controller.signal)).then(response=>{
          if(controller.signal.aborted)return;
          if(response.project_id!==projectId)throw new Error("Unexpected project");
          setIndex(response.vector_index_status ?? null);
        }).catch(error=>{
          if(!controller.signal.aborted)setIndexError(describeApiError(error,"Evidence readiness could not be verified."));
        });
      }).catch(error=>{
        if(!controller.signal.aborted){setDetail(null);setProjectError(describeApiError(error,"The comparison could not be verified."));}
      }).finally(()=>{
        if(!controller.signal.aborted)setChecking(false);
      });
    },0);
    return () => {clearTimeout(timer);controller.abort();};
  },[projectId,retry]);
  if(!detail)return <Notice tone={projectError?"error":"info"}>{projectError||"Loading comparison…"}
    {projectError&&<button className="source-link" onClick={()=>setRetry(value=>value+1)}>Reload comparison</button>}</Notice>;

  const readiness = checking ? "Checking evidence readiness…" :
    index === "ready" ? "Current evidence index verified." :
    index === "reindex_required" ? "The current index needs rebuilding." :
    index === "pending" ? "No verified index is available yet." : indexError || "Evidence readiness is unavailable.";
  return <>
    <Notice>{readiness} {index!=="ready" && "You can ask about stored public metrics. The Assistant checks what evidence and generation are available for each question."}
      {!checking && index!=="ready" && <button className="source-link" onClick={()=>setRetry(value=>value+1)}>Check evidence again</button>}
    </Notice>
    <div className="chat-layout">
      <aside className="chat-context" aria-label="Active comparison">
        <h2 className="text-base font-semibold">Active comparison</h2>
        <div className="chat-context-videos">{detail.content_items.map(item=><article key={item.slot}
          className="chat-context-card" data-content-slot={item.slot} aria-label={item.slot==="content_1"?"Content 1":"Content 2"}>
          <p className="platform-label"><PlatformIcon platform={item.platform}/>{item.slot==="content_1"?"Content 1":"Content 2"}</p>
          <h3 title={item.title??undefined}>{item.title??"Untitled video"}</h3>
          <p className="muted chat-context-creator">{item.creator??"Creator unavailable"}</p>
        </article>)}</div>
        <Link href={`/analyze?${new URLSearchParams({project:projectId})}#evidence`} className="button-primary chat-evidence-link">View evidence</Link>
      </aside>
      <CreatorChatPanel projectId={projectId} indexReady={index==="ready"} allowLimited promptsRemaining={promptsRemaining}
        onPromptsRemaining={setPromptsRemaining}
        allowance={<AnalysisAllowancePanel projectId={projectId} ready={index==="ready"} inline refreshKey={allowanceRevision}
          remaining={promptsRemaining} onRemaining={setPromptsRemaining}/>}
        onResponseComplete={()=>setAllowanceRevision(value=>value+1)}/>
    </div>
  </>;
}

"use client";
import { useEffect, useState } from "react";
import { useAccount } from "./AccountProvider";
import { getProjectUsage, completeAnalysis } from "@/lib/api";
import { describeApiError, timedSignal } from "@/lib/lifecycle";

function hasValidAllowance({assistant_prompt_limit: limit, assistant_remaining: count}: Awaited<ReturnType<typeof getProjectUsage>>) {
  return typeof limit === "number" && Number.isInteger(limit) && limit > 0
    && Number.isInteger(count) && count >= 0 && count <= limit;
}

export function AnalysisAllowancePanel({projectId,jobId,ready=false,showResponseCount=true,inline=false,refreshKey=0,remaining,onRemaining}:{projectId:string;jobId?:string|null;ready?:boolean;showResponseCount?:boolean;inline?:boolean;refreshKey?:number;remaining?:number|null;onRemaining?:(value:number|null)=>void}){
  const {refresh}=useAccount();
  const [usage,setUsage]=useState<Awaited<ReturnType<typeof getProjectUsage>>|null>(null);
  const [error,setError]=useState<string|null>(null);
  useEffect(()=>{
    const controller=new AbortController();
    async function load(){
      try{
        let value=await getProjectUsage(projectId,timedSignal(controller.signal));
        if(controller.signal.aborted)return;
        // Compatibility for already indexed analyses from before automatic settlement.
        // This POST validates readiness on the server and never invokes a model.
        const matchingCompletion = !value.job_id ||
          ((!jobId || jobId===value.job_id) && (value.job_status==="READY" || value.job_status==="PARTIAL_READY"));
        if(ready && matchingCompletion && ["reserved","processing"].includes(value.analysis_state)){
          await completeAnalysis(projectId,false,timedSignal(controller.signal));
          value=await getProjectUsage(projectId,timedSignal(controller.signal));
        }
        if(controller.signal.aborted)return;
        setUsage(value);setError(null);
        onRemaining?.(hasValidAllowance(value) ? value.assistant_remaining : null);
        if(ready && value.analysis_state==="completed")await refresh();
      }catch(e){if(!controller.signal.aborted)setError(describeApiError(e,"Analysis status unavailable."));}
    }
    void load();
    return()=>controller.abort();
  },[projectId,jobId,ready,refresh,refreshKey,onRemaining]);
  if(error)return <p role="alert" className={inline?"assistant-allowance assistant-allowance-error":"notice"}>{error}</p>;
  if(!showResponseCount || !usage || !inline && usage.analysis_state !== "completed")return null;
  if (!hasValidAllowance(usage)) return <span role="status">Assistant prompt allowance is unavailable.</span>;
  const count = remaining ?? usage.assistant_remaining;
  const label=`${count} ${count===1?"prompt":"prompts"} remaining`;
  if(inline)return <span className="assistant-allowance" role="status" aria-label="Assistant allowance">{label}</span>;
  return <section className="analysis-save-row" aria-label="Assistant allowance"><span>{label}</span></section>;
}

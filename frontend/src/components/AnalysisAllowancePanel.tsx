"use client";
import { useEffect, useState } from "react";
import { useAccount } from "./AccountProvider";
import { getProjectUsage, completeAnalysis } from "@/lib/api";

export function AnalysisAllowancePanel({projectId,ready=false,showResponseCount=true,inline=false,refreshKey=0}:{projectId:string;ready?:boolean;showResponseCount?:boolean;inline?:boolean;refreshKey?:number}){
  const {refresh}=useAccount();
  const [usage,setUsage]=useState<Awaited<ReturnType<typeof getProjectUsage>>|null>(null);
  const [error,setError]=useState<string|null>(null);
  useEffect(()=>{
    let active=true;
    async function load(){
      try{
        let value=await getProjectUsage(projectId);
        if(!active)return;
        // Compatibility for already indexed analyses from before automatic settlement.
        // This POST validates readiness on the server and never invokes a model.
        if(ready && ["reserved","processing"].includes(value.analysis_state)){
          await completeAnalysis(projectId,false);
          value=await getProjectUsage(projectId);
        }
        if(!active)return;
        setUsage(value);setError(null);
        if(ready && value.analysis_state==="completed")await refresh();
      }catch(e){if(active)setError(e instanceof Error?e.message:"Analysis status unavailable.");}
    }
    void load();
    return()=>{active=false;};
  },[projectId,ready,refresh,refreshKey]);
  if(error)return <p role="alert" className={inline?"assistant-allowance assistant-allowance-error":"notice"}>{error}</p>;
  if(!showResponseCount || usage?.analysis_state!=="completed")return null;
  const label=`${usage.assistant_remaining} AI ${usage.assistant_remaining===1?"response":"responses"} available`;
  if(inline)return <span className="assistant-allowance" role="status" aria-label="Assistant allowance">{label}</span>;
  return <section className="analysis-save-row" aria-label="Assistant allowance"><span>{label}</span></section>;
}

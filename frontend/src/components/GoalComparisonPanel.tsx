"use client";
import {useEffect,useState} from "react";
import {getCreatorInsightSummary} from "@/lib/api";
import {setComparisonObjective} from "@/lib/app-session";
import {describeApiError,timedSignal} from "@/lib/lifecycle";
import {comparisonValue,outcomeLabel} from "@/lib/intelligence-copy";
import type {CreatorInsightSummaryResponse} from "@/types/project";
import {Icon} from "./ui";
import {ResultBanner} from "./ResultBanner";
const OPTIONS=[["reach","Reach","trend"],["engagement","Like rate","target"]] as const;
export function GoalComparisonPanel({summary,onChange,objective="reach"}:{summary:CreatorInsightSummaryResponse;onChange?:(value:CreatorInsightSummaryResponse)=>void;onCreativeReview?:()=>void;creativeBusy?:boolean;objective?:"reach"|"engagement"|"creative_quality"}){
 const [selected,setSelected]=useState<"reach"|"engagement">(objective==="engagement"?"engagement":"reach"),[error,setError]=useState<string|null>(null),[busy,setBusy]=useState(false);
 useEffect(()=>{if(!onChange)return;const controller=new AbortController();const timer=setTimeout(()=>{setComparisonObjective(summary.project_id,selected);
 if(summary.goal_comparison?.selected_objective!==selected){setBusy(true);getCreatorInsightSummary(summary.project_id,selected,timedSignal(controller.signal)).then(value=>{if(!controller.signal.aborted&&value.project_id===summary.project_id){onChange(value);setError(null);}}).catch(error=>{if(!controller.signal.aborted)setError(describeApiError(error,"Comparison unavailable. Try again."));}).finally(()=>{if(!controller.signal.aborted)setBusy(false);});}else setBusy(false);
 },0);return()=>{controller.abort();clearTimeout(timer);};},[summary.project_id,summary.goal_comparison?.selected_objective,selected,onChange]);
 const observed=summary.intelligence;
 if(observed){
 const current=observed.decisions[selected==="reach"?"reach":"like_rate"];
 const leader=current?.winner_slot;
 return <section className="ui-panel outcome-panel" aria-label="Canonical comparison" aria-busy={busy}>
 <div className="objective-tabs" role="group" aria-label="Comparison objective">{OPTIONS.map(([id,label,icon])=><button type="button" key={id} aria-pressed={selected===id} disabled={busy} onClick={()=>setSelected(id)}><Icon name={icon} size={17}/>{label}</button>)}</div>
 <ResultBanner title={!current?"Comparison unavailable":leader?`Content ${leader.slice(-1)} leads ${current?.comparison_scope === "cross_platform_descriptive" ? "reported " : ""}${selected==="reach"?"reach":"like rate"}`:current.outcome==="tie"?"Within the comparison threshold":"Available evidence"} winner={Boolean(leader)} description={current?.explanation??"Required comparison data is unavailable."}/>
 {current&&<div className="outcome-values">{(["content_1","content_2"] as const).map((slot,index)=><div key={slot}><span>Content {index+1}</span><strong>{comparisonValue(current.values[slot],current.units)}</strong></div>)}</div>}
 {current?.status==="insufficient_evidence"?<p className="muted text-sm mt-3">{current.missing_inputs.join(" ")}</p>:current?.comparison_scope === "cross_platform_descriptive"?<p className="muted text-sm mt-3">Reported counts across platforms; view definitions and audiences differ.</p>:null}
 {error&&<p role="alert">{error}</p>}</section>;
 }
 const current=summary.goal_comparison,decision=current?.selected_objective===selected?current:current?.objective_decisions?.[selected];
 const values=decision&&("raw_objective_values" in decision?decision.raw_objective_values:decision.values);
 const units=selected==="reach"?"views":"percent";
 const ready=decision?.outcome==="content_1"||decision?.outcome==="content_2";
 return <section className="ui-panel outcome-panel" aria-label="Canonical comparison" aria-busy={busy} data-objective={selected}>
 <div className="objective-tabs" role="group" aria-label="Comparison objective">{OPTIONS.map(([id,label,icon])=><button type="button" key={id} aria-pressed={selected===id} disabled={busy} onClick={()=>setSelected(id)}><Icon name={icon} size={17}/>{label}</button>)}</div>
 <ResultBanner title={decision?outcomeLabel(decision.outcome):"Comparison unavailable"} winner={ready} description={selected==="reach"?"Based on confirmed public views.":"Based on comparable public interaction rates."} detail={<><span className="signal-label">Assessment</span><strong>{OPTIONS.find(([id])=>id===selected)?.[1]}</strong><span className="muted">{ready?"Evidence supported":"Evidence limited"}</span></>}/>
 <div className="outcome-values">{(["content_1","content_2"] as const).map((slot,index)=><div key={slot}><span>Content {index+1}</span><strong>{comparisonValue(values?.[slot],units)}</strong></div>)}</div>
 {!ready&&<p className="muted text-sm mt-3">{decision?.outcome==="incomparable"?"These sources are not directly comparable.":decision?.outcome==="tie"?"The difference is within the comparison threshold.":selected==="reach"?"Views are unavailable for one or both videos.":"Complete interaction counts and 1,000+ views per video required."}</p>}
 {error&&<p role="alert" className="mt-3 text-sm text-rose-800">{error}</p>}</section>;
}

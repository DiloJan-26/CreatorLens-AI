import type {IngestionStatusResponse} from "@/types/project";
import { isTerminal, lifecycleLabel } from "@/lib/lifecycle";
import {Icon} from "./ui";
export function IngestionProgressPanel({status,isPolling}:{status:IngestionStatusResponse|null;isPolling:boolean}){
 if(!status||status.status==="READY")return null;
 const terminal=isTerminal(status.status);
 const progress=Number.isFinite(status.progress_percent)?Math.min(100,Math.max(0,status.progress_percent)):null;
 return <section className="processing-card compact-progress" role="status">
   <Icon name={terminal?"shield":"clock"}/>
   <strong>{lifecycleLabel(status.status,status.terminal_reason,status.error_code)}</strong>
   {!terminal && !isPolling && <p>Last reported step. Automatic status checks are paused.</p>}
   {status.status==="PARTIAL_READY" && <p>Some public metrics, transcripts, or timing evidence may be unavailable.</p>}
   {status.status==="FAILED" && (status.error_message || status.error_code) &&
     <p>{status.error_message}{status.error_code && <small> {status.error_code}</small>}</p>}
   {!terminal && progress!==null && <><span>{progress}%</span>
     <div className="processing-track" role="progressbar" aria-label="Analysis progress" aria-valuemin={0} aria-valuemax={100} aria-valuenow={progress}>
       <span style={{width:`${progress}%`}}/>
     </div></>}
 </section>;
}

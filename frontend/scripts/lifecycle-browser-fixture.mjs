import React from "react";
import { createRoot } from "react-dom/client";
import { AccountProvider } from "@/components/AccountProvider";
import { AccountWorkspace } from "@/components/AccountWorkspace";
import { ComparisonWorkspace } from "@/components/ComparisonWorkspace";
import { CreatorChatPage } from "@/components/CreatorChatPage";

const h=React.createElement;
const timestamp="2026-12-15T00:00:00Z";
const makeAnalysis=(project, reservation, job, status, options={})=>({
  project_id:project,reservation_id:reservation,job_id:job,job_status:status,
  reservation_state:status==="FAILED"?"needs_reconciliation":"processing",
  execution_state:status==="FAILED"||status==="READY"?"terminal":"active",
  credit_disposition:"held",reconciliation_required:status==="FAILED",visibility:"active",archived_at:null,
  error_code:status==="FAILED"?"NEEDS_RECONCILIATION":null,terminal_reason:status==="FAILED"?"failed":null,
  cancel_eligible:status==="PENDING",archive_eligible:status==="FAILED",restore_eligible:false,...options,
});
const incident=makeAnalysis("incident","reservation-incident","job-incident","FAILED");
const earlier=makeAnalysis("shared","reservation-earlier","job-earlier","FAILED");
const latest=makeAnalysis("shared","reservation-newer","job-newer","READY",{credit_disposition:"consumed"});
const cancellable=makeAnalysis("working","reservation-working","job-working","PENDING");
const calls=[];
let cancellationMode="",refreshFailure=false,archiveFailure=false,statusReads=0,submitted=false,available=4;
let owner="owner",releaseCancellation;
let blockAdmission=false, releaseBlockedStatus;
const authListeners=new Set();
const account=()=>({
  id:owner, display_name:owner==="owner"?"Owner":"Second owner", plan:"free", role:"user", email:null,
  active_executions:Number(cancellationMode==="ready"||cancellationMode==="provisional"),unverified_executions:0,
  usage:{available,reserved:1,completed:0,granted:5},
});
const project=(id,analysis,isLatest=true)=>({
  project_id:id,analysis,is_latest_attempt:isLatest,content_1_url:"https://youtu.be/"+id+"-one",
  content_2_url:"https://youtu.be/"+id+"-two",content_1_platform:"youtube",content_2_platform:"youtube",
  created_at:timestamp,updated_at:timestamp,status:"created",
});
const oldAttempts=Array.from({length:52},(_,i)=>project("fixture-"+i,null));
const identity=()=>({access_token:"fixture-token-"+owner,user:{id:owner}});
window.fixtureAuth={auth:{
  getClaims:async()=>({data:{claims:{sub:owner,session_id:"session-"+owner}},error:null}),
  getSession:async()=>({data:{session:identity()},error:null}),
  onAuthStateChange:(listener)=>{
    authListeners.add(listener);
    return {data:{subscription:{unsubscribe(){authListeners.delete(listener);}}}};
  },
}};
const response=(value,status=200)=>new Response(JSON.stringify(value),{status,headers:{"Content-Type":"application/json"}});
function applyVisibility(row,archived) {
  Object.assign(row,{visibility:archived?"archived":"active",archived_at:archived?timestamp:null,
    archive_eligible:!archived,restore_eligible:archived});
  return response({...row,visibility_changed:true});
}
window.fetch=async(input,init)=>{
  const url=new URL(String(input),location.origin),method=init?.method||"GET",path=url.pathname;
  if (url.origin!=="http://localhost:8000") throw Error("Unexpected external request");
  calls.push([method,path,url.search,init?.headers?.get("Idempotency-Key")]);
  if(path==="/api/account")return response(account());
  if(path==="/api/account/refresh")return refreshFailure
    ? response({detail:"Verification busy",code:"AUTH_VERIFICATION_UNAVAILABLE",reference:"refresh-reference"},503)
    : response(account());
  if(path==="/api/projects"&&method==="POST")return response({project_id:blockAdmission?"blocked":"submitted",status:"created"},201);
  if(path==="/api/projects"){
    if(owner!=="owner")return response({projects:[]});
    const mode=url.searchParams.get("visibility"),offset=Number(url.searchParams.get("offset"));
    const rows=[project("incident",incident),project("shared",latest),project("shared",earlier,false),
      ...(cancellationMode?[project("working",cancellable)]:[])];
    const visible=mode==="archived"?rows.filter(row=>row.analysis.visibility==="archived")
      : rows.filter(row=>(mode==="history"||row.is_latest_attempt)&&row.analysis.visibility==="active");
    return response({projects:[...visible,...(mode==="history"?oldAttempts:[])].slice(offset,offset+20)});
  }
  if(path.endsWith("/analyses/reservation-incident/archive"))return archiveFailure
    ? response({detail:"Archive temporarily unavailable",reference:"archive-reference"},503) : applyVisibility(incident,true);
  if(path.endsWith("/analyses/reservation-incident/restore"))return applyVisibility(incident,false);
  if(path.endsWith("/analyses/reservation-earlier/archive"))return applyVisibility(earlier,true);
  if(path.endsWith("/jobs/job-working/cancel")){
    await new Promise(resolve=>{releaseCancellation=resolve;});
    if(cancellationMode==="ready") {
      Object.assign(cancellable,{job_status:"READY",terminal_reason:"ready",execution_state:"terminal",cancel_eligible:false});
      return response({...cancellable,cancellation_applied:false,financial_state_verified:true});
    }
    Object.assign(cancellable,{job_status:"FAILED",terminal_reason:"cancelled",error_code:"ANALYSIS_CANCELLED",
      execution_state:"terminal",cancel_eligible:false,reconciliation_required:true,archive_eligible:true});
    if(cancellationMode==="ambiguous")throw new TypeError("Synthetic connection dropped");
    return response({...cancellable,credit_disposition:"released",cancellation_applied:true,financial_state_verified:false});
  }
  if(path.endsWith("/submitted/ingest")){submitted=true;throw new TypeError("Synthetic admission response lost");}
  if(path.endsWith("/blocked/ingest"))return response({detail:"Previous extraction of this source requires reconciliation.",
    code:"HISTORICAL_EXTRACTION_REVIEW",reference:"historical-admission-reference"},409);
  if(path.endsWith("/blocked/status")){
    await new Promise(resolve=>{releaseBlockedStatus=resolve;});
    return response({detail:"Ingestion job not found."},404);
  }
  if(path.endsWith("/working/status")||path.endsWith("/submitted/status")){
    statusReads++;
    const isWorking=path.includes("/working/");
    if(!isWorking&&!submitted)return response({detail:"Ingestion job not found."},404);
    return response({project_id:isWorking?"working":"submitted",job_id:isWorking?"job-working":"job-submitted",
      status:isWorking?cancellable.job_status:"FAILED", progress_percent:100, created_at:timestamp, updated_at:timestamp,
      terminal_reason:isWorking?cancellable.terminal_reason:"failed",error_code:isWorking?cancellable.error_code:"NEEDS_RECONCILIATION"});
  }
  const presentationStatus=/^\/api\/projects\/presentation-(ready|partial|pending)\/status$/.exec(path);
  if(presentationStatus){
    const state=presentationStatus[1],id="presentation-"+state;
    return response({project_id:id,job_id:"job-"+id,status:{ready:"READY",partial:"PARTIAL_READY",pending:"INDEXING"}[state],
      progress_percent:state==="pending"?80:100,created_at:timestamp,updated_at:timestamp});
  }
  if(path.endsWith("/chunks"))return response({detail:"Evidence check unavailable",code:"VECTOR_STORE_UNAVAILABLE"},503);
  if(path.endsWith("/usage"))return response({analysis_state:"failed",assistant_prompt_limit:20,assistant_remaining:15});
  if(path.endsWith("/insights/summary"))return response({detail:"Insights unavailable."},503);
  const matched=/^\/api\/projects\/([^/]+)$/.exec(path);
  if(matched){
    const id=matched[1];
    return response({...project(id,null),content_items:[{slot:"content_1",platform:"youtube",url:"https://youtu.be/metric",
      title:"Stored metrics fixture",views:90311,transcript_available:false,transcript_segment_count:0,extraction_status:"partial"}]});
  }
  throw Error("Unconfigured fixture route "+path);
};

const delay=ms=>new Promise(resolve=>setTimeout(resolve,ms));
const check=(condition,label)=>{if(!condition)throw Error(label);};
const text=()=>document.querySelector("#root").innerText;
async function until(condition,label){
  for(let i=0;i<100;i++){if(condition())return;await delay(20);}
  throw Error(label);
}
const button=label=>[...document.querySelectorAll("button")].find(node=>node.textContent.trim()===label&&!node.disabled);
async function click(label){await until(()=>button(label),"Missing action "+label);button(label).click();}
const count=(method,route)=>calls.filter(([m,p])=>m===method&&p===route).length;
const root=createRoot(document.querySelector("#root"));
function route(path,Component) {
  history.pushState(null,"",path);
  root.render(h(AccountProvider,null,h(Component,{key:path})));
}
function input(index,value) {
  const node=document.querySelector("#content-url-"+index);
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value").set.call(node,value);
  node.dispatchEvent(new Event("input",{bubbles:true}));
}

async function main() {
  route("/workspace",AccountWorkspace);
  await until(()=>text().includes("Credit held for review"),"Incident review missing");
  const tileValue=label=>[...document.querySelectorAll(".usage-tile")]
    .find(tile=>tile.querySelector("p")?.textContent===label)?.querySelector("strong")?.textContent;
  check(tileValue("In progress")==="0","Held credit counted as running");
  check(tileValue("Available")==="4"&&tileValue("Credits held")==="1","Incident credit balance");
  check(!text().includes("An analysis is in progress"),"False running notice");
  archiveFailure=true;
  await click("Archive");
  await click("Confirm archive");
  await until(()=>text().includes("archive-reference")&&!document.querySelector("dialog[open]"),"Archive failure was hidden");
  check(incident.visibility==="active"&&text().includes("Credit held for review"),"Failed archive hid the incident");
  archiveFailure=false;
  await click("Archive");
  await click("Confirm archive");
  await until(()=>incident.visibility==="archived"&&!text().includes("owned-incident")&&!text().includes("Credit held for review"),"Incident did not archive");
  check(tileValue("Credits held")==="1","Archiving reduced the held balance");
  await click("Archived");
  await until(()=>text().includes("Credit held for review"),"Archived incident missing");
  await click("Restore");
  await until(()=>incident.visibility==="active"&&text().includes("Analysis restored"),"Restore did not commit");
  check(tileValue("Credits held")==="1"&&count("POST","/api/projects/incident/ingest")===0,"Restore changed the hold or started execution");
  await click("History");
  await until(()=>text().includes("Earlier attempt"),"Older attempt missing");
  const olderCard=[...document.querySelectorAll("article.owned-project-card")].find(row=>row.innerText.includes("Earlier attempt"));
  [...olderCard.querySelectorAll("button")].find(control=>control.textContent.trim()==="Archive").click();
  await click("Confirm archive");
  await until(()=>earlier.visibility==="archived"&&!text().includes("Earlier attempt"),"Archive targeted the wrong attempt");
  check(count("POST","/api/projects/shared/analyses/reservation-earlier/archive")===1&&latest.visibility==="active",
    "Archive hid the newer attempt");
  await click("Next page");
  await click("Next page");
  await until(()=>calls.some(([m,p,q])=>m==="GET"&&p==="/api/projects"&&q.includes("offset=40")),"Pagination did not reach third page");
  await click("Active workspace");
  await until(()=>text().includes("shared-one")&&!text().includes("Earlier attempt"),"Current card missing");

  refreshFailure=true;
  await click("Refresh account balance");
  await until(()=>text().includes("refresh-reference"),"Structured maintenance error missing");
  check(text().includes("Welcome, Owner")&&text().includes("Available"),"503 cleared a verified account");
  refreshFailure=false;
  for(const mode of ["ready","provisional","ambiguous"]){
    cancellationMode=mode;
    Object.assign(cancellable,makeAnalysis("working","reservation-working","job-working","PENDING"));
    await click("Refresh account balance");
    await click("Cancel analysis");
    check(text().includes("Requests already sent to a provider"),"Cancellation confirmation missing");
    const confirmations=count("POST","/api/projects/working/jobs/job-working/cancel");
    const confirm=button("Confirm cancellation");
    confirm.click();confirm.click();
    await until(()=>releaseCancellation&&document.querySelector("dialog[open] button:disabled"),"Cancellation pending state missing");
    const release=releaseCancellation;
    releaseCancellation=null;
    release();
    await until(()=>!document.querySelector("dialog[open]")&&statusReads>=confirmations+1,"Cancellation verification did not complete");
    check(count("POST","/api/projects/working/jobs/job-working/cancel")===confirmations+1,"Duplicate cancellation");
    if(mode==="ready")check(text().includes("Analysis ready"),"Completion winner was lost");
    if(mode==="provisional")check(text().includes("Checking the current credit status")&&!text().includes("Credit released"),"Provisional release announced");
    if(mode==="ambiguous")check(text().includes("Analysis cancelled"),"Lost cancellation response not recovered");
  }

  available=0;
  await click("Refresh account balance");
  await until(()=>text().includes("0 of 5 analyses available"),"Cached zero-credit state was not established");
  route("/analyze?new=1",ComparisonWorkspace);
  await until(()=>document.querySelector("#content-url-1"),"Comparison form missing");
  input(1,"https://youtu.be/example-one");
  input(2,"https://youtu.be/example-two");
  await delay(10);
  const form=document.querySelector("form");
  form.requestSubmit();form.requestSubmit();
  await until(()=>text().includes("Analysis interrupted"),"Ambiguous admission did not recover");
  check(!text().includes("100%"),"Failure displayed 100 percent");
  check(count("POST","/api/projects")===1&&count("POST","/api/projects/submitted/ingest")===1,"Duplicate paid admission");
  check(calls.find(([,p])=>p==="/api/projects/submitted/ingest")[3]==="ingest-submitted","Admission key changed");
  const recoveredRoute=location.pathname+location.search;
  const recoveredParams=new URLSearchParams(location.search);
  check(recoveredParams.get("project")==="submitted"&&recoveredParams.get("job")==="job-submitted"&&!recoveredParams.has("new"),"Recovered route lost the exact job");
  await until(()=>calls.some(([method,path,search])=>method==="GET"&&path==="/api/projects/submitted/status"&&search==="?job_id=job-submitted"),
    "Recovered terminal route did not confirm the exact job");
  const stopped=statusReads;
  await delay(1300);
  check(statusReads===stopped,"Terminal job resumed polling");
  await until(()=>text().includes("90,311"),"Retained public metrics missing");
  const storedWarning="These may include partial results or evidence from another attempt.";
  check(text().includes(storedWarning),"Failed attempt lost its stored-result warning");
  for(const state of ["ready","partial"]){
    const current="/analyze?project=presentation-"+state+"&job=job-presentation-"+state;
    route(current,ComparisonWorkspace);
    await until(()=>text().includes("Analysis ready")&&text().includes("90,311"),"Successful result missing for "+state);
    check(text().includes("Content unavailable"),"Specific missing-content indicator was hidden");
    for(const tab of ["Overview","Insights","Evidence"]){
      const link=[...document.querySelectorAll('[aria-label="Comparison sections"] a')].find(el=>el.textContent===tab);
      link.click();
      await until(()=>link.getAttribute("aria-current")==="location","Could not open "+tab);
      check(text().includes("Analysis ready")&&!text().includes(storedWarning)&&!text().includes("timing evidence")
        &&!document.querySelector('[role="progressbar"]'),"Unexpected success presentation for "+state+" "+tab);
    }
    await until(()=>text().includes("Search unavailable"),"Evidence Search readiness was obscured by successful analysis");
  }
  route("/analyze?project=presentation-ready&job=job-presentation-ready&history=1",ComparisonWorkspace);
  await until(()=>text().includes("Analysis ready")&&text().includes(storedWarning),"Successful historical result lost its warning");
  route("/analyze?project=presentation-pending&job=job-presentation-pending",ComparisonWorkspace);
  await until(()=>document.querySelector('[role="progressbar"][aria-valuenow="80"]')&&text().includes(storedWarning),"Pending progress or stored-results warning missing");
  check(!text().includes("Analysis ready"),"Pending result shown as ready");

  route("/workspace",AccountWorkspace);
  route(recoveredRoute,ComparisonWorkspace);
  await until(()=>text().includes("Analysis interrupted")&&statusReads>stopped,"Recovered route did not restore the terminal job");
  check(calls.some(([method,path,search])=>method==="GET"&&path==="/api/projects/submitted/status"&&search==="?job_id=job-submitted"),"Recovered route did not read the exact job");
  check(count("POST","/api/projects/submitted/ingest")===1,"Restoring the route repeated admission");

  const admissionKey="creatorlens_admission_owner";
  sessionStorage.setItem(admissionKey,JSON.stringify({phase:"admitting",projectId:"submitted"}));
  route(recoveredRoute+"&history=1",ComparisonWorkspace);
  await until(()=>text().includes("Analysis interrupted"),"Historical exact job was not loaded");
  check(sessionStorage.getItem(admissionKey)!==null&&new URLSearchParams(location.search).get("history")==="1",
    "Reading a historical job resolved a separate pending admission");
  sessionStorage.removeItem(admissionKey);

  route("/chat?project=submitted",CreatorChatPage);
  await until(()=>text().includes("Evidence check unavailable"),"Unknown readiness not disclosed");
  check(!text().includes("Current evidence index verified"),"Unknown index shown as ready");
  await until(()=>text().includes("15 prompts remaining")&&document.querySelector("textarea")&&!document.querySelector("textarea").disabled,
    "Canonical questions unavailable despite a verified Assistant allowance");

  blockAdmission=true;
  available=4;
  route("/analyze?new=1",ComparisonWorkspace);
  await until(()=>document.querySelector("#content-url-1"),"Blocked comparison form missing");
  input(1,"https://youtu.be/blocked-example");
  input(2,"https://youtu.be/example-two");
  await delay(10);
  document.querySelector("form").requestSubmit();
  await until(()=>releaseBlockedStatus&&text().includes("HISTORICAL_EXTRACTION_REVIEW"),"Structured historical denial missing");
  check(!button("Start a different comparison")&&text().includes("An analysis admission needs verification"),
    "Historical denial resolved before the status lookup");
  releaseBlockedStatus();
  await until(()=>text().includes("No analysis credit was reserved.")&&button("Start a different comparison"),
    "Verified historical denial left a pending admission");
  check(!button("Retry same admission")&&!text().includes("Analysis interrupted")&&
    !text().includes("Queued")&&count("POST","/api/projects/blocked/ingest")===1,"Rejected admission started or replayed work");
  await click("Start a different comparison");
  check(sessionStorage.getItem(admissionKey)===null,"Confirmed rejection left a pending intent");
  route("/workspace",AccountWorkspace);
  await until(()=>text().includes("incident-one"),"The verified owner's card did not reload");
  check(tileValue("Available")==="4"&&tileValue("In progress")==="0","Historical denial changed the workspace balance");
  owner="second-owner";
  for(const listener of authListeners)listener("SIGNED_IN",identity());
  await until(()=>text().includes("Welcome, Second owner"),"Replacement identity was not restored");
  check(!text().includes("incident-one"),"Previous owner data survived replacement");
}
main().then(()=>report("PASS"),error=>report("FAIL: "+error.message));
function report(value){
  const output=document.createElement("output");
  output.id="lifecycle-result";output.textContent=value;document.body.append(output);
}

/* Isolated SDK, transport and SSR contract checks. No browser or external connections. */
import fs from "node:fs";
import path from "node:path";
import Module from "node:module";
import assert from "node:assert/strict";
import ts from "typescript";
import React from "react";
import {renderToStaticMarkup} from "react-dom/server";
const root=path.resolve("src");
let proxyThrows=false,proxyError=null,token="synthetic-access-token",sessionError=null,callbackError=null,callbackThrows=false,proxyClaims=null;
let navigationPath="/login",navigationParams="";
const cookieJar=()=>{const rows=[];return {set(...args){rows.push(args.length===1?args[0]:{name:args[0],value:args[1],...args[2]});},getAll:()=>rows};};
const calls=[],events=[];
const storage=()=>{const data=new Map();return {get length(){return data.size;},key:i=>[...data.keys()][i],getItem:k=>data.get(k)??null,setItem:(k,v)=>data.set(k,v),removeItem:k=>data.delete(k)};};
globalThis.window={localStorage:storage(),sessionStorage:storage(),dispatchEvent:event=>events.push(event.type),location:{origin:"http://localhost:3000"}};
globalThis.CustomEvent=class extends Event{constructor(type,init){super(type);this.detail=init?.detail;}};
let oauthError=null;const oauthCalls=[];
const sdk={auth:{signInWithOAuth:async options=>{oauthCalls.push(options);return {error:oauthError};},getSession:async()=>({data:{session:token?{access_token:token}:null},error:sessionError})}};
const cache=new Map();
function load(file){
  file=path.resolve(file);
  if(cache.has(file))return cache.get(file).exports;
  const compiledModule=new Module(file);cache.set(file,compiledModule);compiledModule.filename=file;compiledModule.paths=Module._nodeModulePaths(path.dirname(file));
  compiledModule.require=name=>{
    if(name.endsWith("supabase/browser"))return {browserAuth:()=>sdk};
    if(name==="@/lib/supabase/server")return {siteOrigin:()=>"http://localhost:3000",serverAuth:async()=>({auth:{exchangeCodeForSession:async code=>{calls.push({code});if(callbackThrows)throw Error("Synthetic SDK failure");return {error:callbackError};}}})};
    if(name==="@supabase/ssr")return {createServerClient:(url,key,options)=>({auth:{getClaims:async()=>{if(proxyThrows)throw Error("Synthetic verification outage");options.cookies.setAll([{name:"sb-fixture",value:"synthetic-cookie",options:{path:"/"}}]);return {data:proxyClaims?{claims:proxyClaims}:null,error:proxyError};}}})};
    if(name==="next/server")return {NextResponse:class {constructor(body,init){this.body=body;this.status=init?.status;}static next(){return {headers:new Headers(),cookies:cookieJar()};}static redirect(location,init){return {location:String(location),headers:init?.headers??new Headers(),cookies:cookieJar()};}}};
    if(name==="next/navigation")return {usePathname:()=>navigationPath,useSearchParams:()=>new URLSearchParams(navigationParams)};
    if(name==="next/image")return function MockImage(props){const imageProps={...props};delete imageProps.unoptimized;delete imageProps.priority;return React.createElement("img",imageProps);};
    if(name==="next/link")return function MockLink({children,...props}){return React.createElement("a",props,children);};
    if(name==="./ui")return {Icon:()=>null,Dialog:function MockDialog({children,title,open}){return open?React.createElement("section",null,React.createElement("h2",null,title),children):null;}};
    if(name.startsWith("@/")||name.startsWith("./")){
      const base=name.startsWith("@/")?path.join(root,name.slice(2)):path.resolve(path.dirname(file),name);
      const target=[base,base+".ts",base+".tsx"].find(file=>fs.existsSync(file)&&fs.statSync(file).isFile());
      if(target)return load(target);
    }
    return Module.prototype.require.call(compiledModule,name);
  };
  const code=ts.transpileModule(fs.readFileSync(file,"utf8"),{compilerOptions:{jsx:ts.JsxEmit.ReactJSX,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020,esModuleInterop:true}}).outputText;
  compiledModule._compile(code,file);return compiledModule.exports;
}
const transport=load(path.join(root,"lib/auth-transport.ts"));
assert.equal((await transport.authorizedHeaders({"Content-Type":"application/json"})).get("Authorization"),"Bearer synthetic-access-token");
assert.equal((await transport.authorizedHeaders({"Content-Type":"application/json"})).get("Content-Type"),"application/json");
token=null;await assert.rejects(()=>transport.authorizedHeaders(),error=>error.status===401);token="synthetic-access-token";
process.env.NEXT_PUBLIC_APPLICATION_ACCESS_MODE="disabled";assert.equal((await transport.authorizedHeaders()).get("Authorization"),"Bearer synthetic-access-token");
const session=load(path.join(root,"lib/app-session.ts"));
session.setActiveProjectId("owned-project");session.setChatSessionId("owned-project","owned-session");session.setChatDraft("owned-project","private draft");session.setComparisonObjective("owned-project","engagement");
window.localStorage.setItem("unrelated","preserved");session.clearAccountWorkspace();
assert.equal(session.getActiveProjectId(),null);assert.equal(session.getChatSessionId("owned-project"),null);assert.equal(session.getChatDraft("owned-project"),"");assert.equal(session.getComparisonObjective("owned-project"),"reach");assert.equal(window.localStorage.getItem("unrelated"),"preserved");
const api=load(path.join(root,"lib/api.ts"));
globalThis.fetch=async(url,init)=>{calls.push({url:String(url),init});return new Response(JSON.stringify({id:"owned-user"}),{status:200});};
await api.getAccount();assert.equal(calls.at(-1).init.headers.get("Authorization"),"Bearer synthetic-access-token");assert(!calls.at(-1).url.includes("synthetic-access-token"));assert.equal(calls.at(-1).init.redirect,"error");
globalThis.fetch=async(url,init)=>{calls.push({url:String(url),init});return new Response('event: done\ndata: {"status":"complete"}\n\n',{headers:{"Content-Type":"text/event-stream"}});};
await api.streamChatResponse("owned-project",{session_id:"owned-session",message:"views",objective:"reach"},{});assert.equal(JSON.parse(calls.at(-1).init.body).objective,"reach");assert.equal(calls.at(-1).init.headers.get("Authorization"),"Bearer synthetic-access-token");assert(!calls.at(-1).url.includes("synthetic-access-token"));
const recoveredSubmission={session_id:"owned-session",message:"Compare views and like rate.",submission_id:"91a7b74e-ddb8-4dfe-a3b2-77061824c98b"};
const promptDispositions=[],remainingPrompts=[],replayedText=[];
let conversationReads=0;
globalThis.fetch=async(url,init)=>{
  calls.push({url:String(url),init});
  const status=conversationReads++===0?"running":"partial";
  const accepted='event: submission\ndata: {"session_id":"owned-session","remaining":4}\n\n';
  const partial=status==="partial"?'event: token\ndata: {"text":"Verified metrics"}\n\nevent: error\ndata: {"message":"A source was unavailable."}\n\n':'';
  return new Response(accepted+partial+'event: done\ndata: '+JSON.stringify({status})+'\n\n');
};
for(let i=0;i<2;i++)await api.streamChatResponse("owned-project",recoveredSubmission,{
  onDisposition:status=>promptDispositions.push(status),
  onSubmission:count=>remainingPrompts.push(count),
  onToken:text=>replayedText.push(text),
});
assert.deepEqual(promptDispositions,["running","partial"]);
assert.deepEqual(remainingPrompts,[4,4]);
assert.deepEqual(replayedText,["Verified metrics"]);
assert.deepEqual(calls.slice(-2).map(call=>JSON.parse(call.init.body)),[recoveredSubmission,recoveredSubmission]);
assert(calls.slice(-2).every(call=>call.url.endsWith("/chat/submissions/stream")));
globalThis.fetch=async()=>new Response(JSON.stringify({detail:"Session expired"}),{status:401});await assert.rejects(()=>api.getAccount(),error=>error.status===401);assert(events.includes("creatorlens_session_expired"));
globalThis.fetch=async()=>new Response(JSON.stringify({detail:{code:"analysis_limit_reached",message:"Free analysis limit reached"}}),{status:403});await assert.rejects(()=>api.getAccount(),error=>error.message==="Free analysis limit reached");assert(events.includes("creatorlens_quota_exhausted"));
globalThis.fetch=async()=>new Response(JSON.stringify({detail:"Try later"}),{status:429,headers:{"Retry-After":"42"}});await assert.rejects(()=>api.getAccount(),error=>error.status===429&&error.retryAfter==="42");
const activeEventCount=events.length;
globalThis.fetch=async()=>new Response(JSON.stringify({
  detail:"Sign-in verification is temporarily unavailable.",
  code:"AUTH_VERIFICATION_UNAVAILABLE",reference:"request-1",
}),{status:503,headers:{"Retry-After":"60"}});
await assert.rejects(()=>api.getAccount(),error=>error.status===503&&error.retryAfter==="60"&&
  error.code==="AUTH_VERIFICATION_UNAVAILABLE"&&error.reference==="request-1");
assert.equal(events.length,activeEventCount);
sessionError={status:503};await assert.rejects(()=>api.getAccount(),error=>error.status===503);
assert.equal(events.length,activeEventCount);sessionError=null;
globalThis.fetch=async()=>new Response(JSON.stringify({
  detail:[{loc:["body","message"],msg:"Field is required."},{msg:"Invalid value."},
    {loc:["body","<script>"],msg:"Unexpected field."}],code:"INVALID_REQUEST",
}),{status:422});
await assert.rejects(()=>api.getAccount(),error=>error.message==="message: Field is required. Invalid value. Unexpected field."&&error.code==="INVALID_REQUEST");
const input={session_id:"owned-session",message:"explain"};
let terminal,partial="",errors=[],sent=0;
const handlers={onDone:()=>{terminal=true;},onToken:text=>{partial+=text;},onError:error=>errors.push(error)};
globalThis.fetch=async()=>{sent++;return new Response(
  'event: token\ndata: {"text":"partial"}\n\nevent: done\ndata: {"session_id":"owned-session"}\n',
);};
await api.streamChatResponse("owned-project",input,handlers);
assert.equal(terminal,undefined);assert.equal(partial,"partial");assert.equal(sent,1);
assert.equal(errors.at(-1).code,"STREAM_INTERRUPTED");
globalThis.fetch=async()=>new Response(
  'event: error\ndata: {"message":"Try later","code":"RATE_LIMITED","status":429,"retry_after":"42","reference":"request-2"}\n\n',
);
await api.streamChatResponse("owned-project",input,handlers);
assert.equal(errors.at(-1).status,429);assert.equal(errors.at(-1).retryAfter,"42");assert.equal(errors.at(-1).reference,"request-2");
const retryDate="Thu, 01 Jan 1970 00:00:04 GMT";
globalThis.fetch=async()=>new Response('event: error\ndata: '+JSON.stringify({message:"Try later",status:429,retry_after:retryDate})+'\n\n');
await api.streamChatResponse("owned-project",input,handlers);
assert.equal(errors.at(-1).retryAfter,retryDate);

let oldReply,started;
const startedPromise=new Promise(resolve=>{started=resolve;});
globalThis.fetch=async()=>new Promise(resolve=>{oldReply=resolve;started();});
const oldAccount=api.getAccount();
await startedPromise;
token="replacement-session";transport.observeSession(token);
const oldExpiredCount=events.filter(event=>event==="creatorlens_session_expired").length;
oldReply(new Response(JSON.stringify({detail:"Old session expired"}),{status:401}));
await assert.rejects(oldAccount,{name:"AbortError"});
assert.equal(events.filter(event=>event==="creatorlens_session_expired").length,oldExpiredCount);
token="synthetic-access-token";transport.observeSession(token);

globalThis.sessionStorage=window.sessionStorage;
session.saveAdmissionIntent("owned-user",{phase:"admitting",projectId:"project 1"});
assert.deepEqual(session.readAdmissionIntent("owned-user"),{phase:"admitting",projectId:"project 1"});
assert.equal(session.readAdmissionIntent("another-user"),null);
const requests=[];
globalThis.fetch=async(url,init)=>{
  requests.push({ url:new URL(url), method:init.method??"GET", key:init.headers.get("Idempotency-Key") });
  return new Response("{}",{status:200});
};
await api.refreshAccount();
await api.listOwnedProjects("archived",20,40);
await api.cancelAnalysis("project 1","job 1");
await api.setAnalysisVisibility("project 1","reservation 1","archive");
await api.setAnalysisVisibility("project 1","reservation 1","restore");
await api.startProjectIngestion("project 1");
await api.getProjectIngestionStatus("project 1","job 1");
await api.startProjectIngestion(session.readAdmissionIntent("owned-user").projectId);
assert.deepEqual(requests.map(({url,method})=>[method,url.pathname+url.search]),[
  ["POST","/api/account/refresh"],["GET","/api/projects?visibility=archived&limit=20&offset=40"],
  ["POST","/api/projects/project%201/jobs/job%201/cancel"],["POST","/api/projects/project%201/analyses/reservation%201/archive"],
  ["POST","/api/projects/project%201/analyses/reservation%201/restore"],["POST","/api/projects/project%201/ingest"],
  ["GET","/api/projects/project%201/status?job_id=job+1"],["POST","/api/projects/project%201/ingest"],
]);
assert.equal(requests[5].key,"ingest-project 1");
assert.equal(requests[7].key,requests[5].key);
session.clearAccountWorkspace();
assert.equal(session.readAdmissionIntent("owned-user"),null);

const lifecycle=load(path.join(root,"lib/lifecycle.ts"));
const {watchJob}=load(path.join(root,"lib/job-polling.ts"));
assert.equal(lifecycle.retryAfterMs("42",0),42000);
assert.equal(lifecycle.retryAfterMs("Thu, 01 Jan 1970 00:00:04 GMT",0),4000);
const activeAnalysis={credit_disposition:"held",reconciliation_required:false};
assert.equal(lifecycle.creditLabel(activeAnalysis),"Credit reserved");
assert.equal(lifecycle.creditLabel({...activeAnalysis,reconciliation_required:true}),"Credit held for review");
const attempts=Array.from({length:52},(_,n)=>({project_id:"same-project",analysis:{reservation_id:`r-${n}`}}));
assert.equal(lifecycle.appendWorkspacePage(attempts.slice(0,40),attempts.slice(39)).length,52);
function job(status,job_id="one"){return {project_id:"parent",job_id,status};}
const delay=ms=>new Promise(resolve=>setTimeout(resolve,ms));
let first,loads=0,observed=[],failures=[];
const poll=new AbortController();
watchJob({target:{projectId:"parent",jobId:"one"},
  load:()=>++loads===1?new Promise(resolve=>{first=resolve;}):Promise.resolve(job("FAILED")),
  signal:poll.signal,interval:2,failureLimit:3,onStatus:value=>observed.push(value.status),onFailure:error=>failures.push(error),
});
await delay(8);assert.equal(loads,1);
first(job("INDEXING"));await delay(16);
assert.deepEqual(observed,["INDEXING","FAILED"]);assert.equal(loads,2);assert.equal(failures.length,0);
const obsolete=new AbortController();let last;
watchJob({target:{projectId:"parent",jobId:"one"},load:()=>new Promise(resolve=>{last=resolve;}),
  signal:obsolete.signal,interval:2,failureLimit:3,onStatus:()=>assert.fail("Obsolete status applied"),onFailure:()=>assert.fail("Obsolete error applied")});
obsolete.abort();last(job("INDEXING"));await delay(5);
const mismatch=new AbortController();
watchJob({target:{projectId:"parent",jobId:"one"},load:async()=>job("INDEXING","other"),
  signal:mismatch.signal,interval:2,failureLimit:3,onStatus:()=>assert.fail("Wrong job applied"),onFailure:error=>failures.push(error)});
await delay(5);assert.equal(failures.at(-1).code,"JOB_ID_MISMATCH");
const unknownStatus=new AbortController();
watchJob({target:{projectId:"parent",jobId:"one"},load:async()=>job(null),
  signal:unknownStatus.signal,interval:2,failureLimit:3,onStatus:()=>assert.fail("Unknown job state applied"),onFailure:error=>failures.push(error)});
await delay(5);assert.equal(failures.at(-1).code,"JOB_STATUS_UNVERIFIED");
const limited=new AbortController();let limitedReads=0;
watchJob({target:{projectId:"parent",jobId:"one"},load:async()=>{
  limitedReads++;throw new transport.ApiError(429,"Wait","1","RATE_LIMITED");
},signal:limited.signal,interval:2,failureLimit:3,onStatus:()=>assert.fail("Unexpected status"),onFailure:()=>assert.fail("Unexpected stop")});
await delay(15);assert.equal(limitedReads,1);limited.abort();
console.log("Lifecycle contracts passed: exact identities, stable admission key, session fencing, capacity labels, pagination identity and terminal polling.");
const {GoogleSignIn}=load(path.join(root,"components/GoogleSignIn.tsx"));const login=renderToStaticMarkup(React.createElement(GoogleSignIn));assert(login.includes("Continue with Google")&&!login.includes('type="password"'));
const {FreeAnalysisLimitDialog}=load(path.join(root,"components/AccountProvider.tsx"));const dialog=renderToStaticMarkup(React.createElement(FreeAnalysisLimitDialog,{open:true,onClose:()=>{}}));assert(dialog.includes("Free analysis limit reached")&&dialog.includes("Your existing analyses remain available.")&&dialog.includes("Subscription plans are coming soon.")&&!dialog.includes("checkout"));
const callback=load(path.join(root,"app/auth/callback/route.ts"));let response=await callback.GET({nextUrl:new URL("http://localhost:3000/auth/callback?code=fixture-code&next=https://attacker.invalid")});assert.equal(response.location,"http://localhost:3000/workspace");assert.equal(response.headers["Cache-Control"],"private, no-store");
callbackError=new Error("synthetic failure");response=await callback.GET({nextUrl:new URL("http://localhost:3000/auth/callback?code=invalid")});assert.equal(response.location,"http://localhost:3000/login?error=oauth");
console.log("Auth contracts passed: Bearer transport, authenticated SSE, session/cache clearing, 401/403/429, Google-only UI, quota dialog and fixed PKCE callback destination. SDK mocked; not live OAuth/browser acceptance.");

process.env.APPLICATION_ACCESS_MODE="disabled";process.env.NEXT_PUBLIC_APPLICATION_ACCESS_MODE="disabled";
process.env.NEXT_PUBLIC_SUPABASE_URL="https://auth.example";process.env.NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY="synthetic-publishable-key";process.env.NEXT_PUBLIC_SITE_URL="https://creatorlens.example";
const {proxy}=load(path.join(root,"proxy.ts"));
const request={nextUrl:new URL("https://untrusted.invalid/analyze?next=https://attacker.invalid"),cookies:{getAll:()=>[],set:()=>{}}};
response=await proxy(request);assert.equal(response.location,"https://creatorlens.example/login");assert.equal(response.headers.get("Cache-Control"),"private, no-store");assert.equal(response.cookies.getAll()[0].name,"sb-fixture");
proxyClaims={sub:"synthetic-user"};response=await proxy(request);assert.equal(response.location,undefined);assert.equal(response.headers.get("Cache-Control"),"private, no-store");
proxyError={status:503};response=await proxy(request);assert.equal(response.status,503);assert.equal(response.location,undefined);proxyError=null;
process.env.NEXT_PUBLIC_SITE_URL="";response=await proxy(request);assert.equal(response.status,503);
proxyThrows=true;response=await proxy(request);assert.equal(response.status,503);proxyThrows=false;
console.log("Proxy contracts passed: verified-claim gating, refresh-cookie propagation, trusted-origin redirect and missing-configuration denial. SDK mocked.");

callbackThrows=true;response=await callback.GET({nextUrl:new URL("http://localhost:3000/auth/callback?code=private-fixture-code")});assert.equal(response.location,"http://localhost:3000/login?error=oauth");callbackThrows=false;
process.env.NEXT_PUBLIC_SITE_URL="https://creatorlens.example";
process.env.APPLICATION_ACCESS_MODE="disabled";process.env.NEXT_PUBLIC_APPLICATION_ACCESS_MODE="authenticated";response=await proxy(request);assert.equal(response.headers.get("Cache-Control"),"private, no-store");
process.env.APPLICATION_ACCESS_MODE="authenticated";process.env.NEXT_PUBLIC_APPLICATION_ACCESS_MODE="disabled";response=await proxy(request);assert.equal(response.headers.get("Cache-Control"),"private, no-store");
console.log("Acceptance regressions passed: callback failures fail closed; obsolete mode variables cannot disable authentication.");

const nextConfigSource=fs.readFileSync(path.resolve("next.config.ts"),"utf8");
const nextConfigCode=ts.transpileModule(nextConfigSource,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText;
const configModule=new Module(path.resolve("next.config.ts"));configModule._compile(nextConfigCode,"next.config.ts");
const ignored=configModule.exports.default.logging.incomingRequests.ignore;
assert(ignored.some(pattern=>pattern.test("/auth/callback?code=synthetic-sensitive-code")));
assert(!ignored.some(pattern=>pattern.test("/workspace")));
console.log("OAuth callback development request logs suppressed without hiding normal workspace requests.");

// Public build-time configuration never becomes an authorization or quota authority.
{
  const keys=["NODE_ENV","NEXT_PUBLIC_API_BASE_URL","NEXT_PUBLIC_APPLICATION_ACCESS_MODE","NEXT_PUBLIC_STATUS_POLL_INTERVAL_MS"];
  const previous=Object.fromEntries(keys.map(key=>[key,process.env[key]]));
  const apiFile=path.join(root,"lib/api.ts"),uiFile=path.join(root,"lib/ui-config.ts");
  try {
    process.env.NODE_ENV="production";
    process.env.NEXT_PUBLIC_APPLICATION_ACCESS_MODE="authenticated";
    process.env.NEXT_PUBLIC_API_BASE_URL="http://insecure.invalid";
    cache.delete(apiFile);assert.throws(()=>load(apiFile),/trusted API origin/);
    process.env.NEXT_PUBLIC_API_BASE_URL="https://api.fixture.invalid";
    cache.delete(apiFile);assert.equal(typeof load(apiFile).checkBackend,"function");
    process.env.NEXT_PUBLIC_STATUS_POLL_INTERVAL_MS="1500";
    cache.delete(uiFile);assert.equal(load(uiFile).uiConfig.pollIntervalMs,1500);
    process.env.NEXT_PUBLIC_STATUS_POLL_INTERVAL_MS="0";
    cache.delete(uiFile);assert.throws(()=>load(uiFile),/Invalid public polling/);
    for (const component of ["GoogleSignIn.tsx","AccountProvider.tsx"]) {
      assert(!fs.readFileSync(path.join(root,"components",component),"utf8").includes("five free comparisons"));
    }
  } finally {
    for (const key of keys) { if(previous[key]===undefined)delete process.env[key];else process.env[key]=previous[key]; }
    cache.delete(apiFile);cache.delete(uiFile);
  }
  console.log("Configuration contracts passed: trusted deployed API origins, bounded environment-driven polling and no fixed client credit promise.");
}

// The same Google OAuth redirect serves registration and return sign-in.
process.env.NEXT_PUBLIC_SITE_URL="https://wrong.fixture.invalid";
const {startGoogleSignIn}=load(path.join(root,"lib/google-auth.ts"));
await assert.rejects(()=>startGoogleSignIn(),/trusted sign-in origin/);
assert.equal(oauthCalls.length,0);
process.env.NEXT_PUBLIC_SITE_URL=window.location.origin;
oauthError=Error("private SDK details");
await assert.rejects(()=>startGoogleSignIn(),error=>error.message==="Google sign-in could not be started. Please try again.");
oauthError=null;oauthCalls.length=0;
await Promise.all([startGoogleSignIn(),startGoogleSignIn()]);
assert.equal(oauthCalls.length,1);
assert.equal(oauthCalls[0].provider,"google");
assert.equal(oauthCalls[0].options.redirectTo,window.location.origin+"/auth/callback");
assert.equal(oauthCalls[0].options.queryParams.prompt,"select_account");
assert.equal(oauthCalls[0].options.scopes,"openid email profile");
const navbar=fs.readFileSync(path.join(root,"components/AppNavbar.tsx"),"utf8");
assert(!navbar.includes("setAuth")&&!navbar.includes("open={auth}"));
for(const file of ["app/page.tsx","components/WorkspaceCTA.tsx","components/LandingHero.tsx","components/LandingComparisonPreview.tsx"]){
  const source=fs.readFileSync(path.join(root,file),"utf8");assert(source.includes("WorkspaceEntry"));assert(!/href="\/analyze"/.test(source));
}
console.log("Direct OAuth contracts passed: trusted callback, Google-only identity, account chooser, duplicate suppression, recoverable errors and shared public entry actions without sign-in dialogs.");

// Homepage entry actions reflect verified account restoration, not button-specific auth paths.
const accountExports=load(path.join(root,"components/AccountProvider.tsx"));
const originalUseAccount=accountExports.useAccount;
let entryState={account:null,loading:false};
accountExports.useAccount=()=>entryState;
const {WorkspaceEntry}=load(path.join(root,"components/WorkspaceEntry.tsx"));
const entryMarkup=(label, signedInLabel)=>renderToStaticMarkup(React.createElement(WorkspaceEntry,{signedInLabel},label));
for(const label of ["Get started","Try CreatorLens","Compare two videos"]) {
  const html=entryMarkup(label,label==="Compare two videos"?undefined:"Go to Workspace");
  assert(html.includes("<button")&&html.includes(label)&&!html.includes('href="/workspace"'));
}
entryState={account:{id:"synthetic-signed-in"},loading:false};
for(const label of ["Get started","Try CreatorLens"]) {
  const html=entryMarkup(label,"Go to Workspace");
  assert(html.includes('href="/workspace"')&&html.includes("Go to Workspace")&&!html.includes(label)&&!html.includes("<button"));
}
assert(entryMarkup("Compare two videos").includes("Compare two videos"));
entryState={account:null,loading:true};
const restoringEntry=entryMarkup("Get started","Go to Workspace");
assert(restoringEntry.includes("disabled")&&restoringEntry.includes("Restoring session...")&&!restoringEntry.includes("Get started"));
entryState={account:null,loading:false};assert(entryMarkup("Get started","Go to Workspace").includes("Get started"));
accountExports.useAccount=originalUseAccount;
const navbarSource=fs.readFileSync(path.join(root,"components/AppNavbar.tsx"),"utf8");
const homeSource=fs.readFileSync(path.join(root,"app/page.tsx"),"utf8");
assert.equal((navbarSource.match(/signedInLabel=/g)||[]).length,2,'Desktop and mobile entries need the same session-aware label');
assert(homeSource.includes('signedInLabel={<>Go to Workspace'));
assert(homeSource.includes('Compare two videos <Icon'));
assert(!navbarSource.includes("Your analyses"));
assert(fs.readFileSync(path.join(root,"components/AccountProvider.tsx"),"utf8").includes('>Workspace</Link>'));
console.log("Landing session contracts passed: signed-out Google entries, signed-in Workspace links, session-restoration state, logout labels and generic navigation. OAuth callback remains fixed to /workspace.");

const originalAccountMenu=accountExports.AccountMenu;
accountExports.useAccount=()=>({account:{id:"synthetic-signed-in"}});
accountExports.AccountMenu=function MockAccountMenu(){return null;};
const {AppNavbar}=load(path.join(root,"components/AppNavbar.tsx"));
session.setActiveProjectId("remembered-project");
const navMarkup=(page,params)=>{
  navigationPath=page;
  navigationParams=params;
  return renderToStaticMarkup(React.createElement(AppNavbar,null,"Fixture"));
};
const analysesNav=navMarkup("/workspace","project=remembered-project");
assert.match(analysesNav,/href="\/dashboard"[^>]*>LLM Observability/);
assert(!analysesNav.includes("scope=comparison"));
for(const page of ["/analyze","/chat"]) {
  assert.match(navMarkup(page,"project=selected-project"),/href="\/dashboard\?scope=comparison&amp;project=selected-project"[^>]*>LLM Observability/);
}
navigationPath="/login";navigationParams="";
session.clearActiveProjectId();
accountExports.useAccount=originalUseAccount;
accountExports.AccountMenu=originalAccountMenu;
console.log("Observability navigation contracts passed: Analyses opens account-wide reporting and Compare and Assistant links carry the active comparison.");

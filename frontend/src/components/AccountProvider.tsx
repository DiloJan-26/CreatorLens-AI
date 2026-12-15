"use client";
import { createContext,useContext,useEffect,useState,useCallback,useRef,type ReactNode } from "react";
import { usePathname,useRouter } from "next/navigation";
import Link from "next/link";
import { browserAuth } from "@/lib/supabase/browser";
import { clearAccountWorkspace } from "@/lib/app-session";
import { getAccount,refreshAccount,revokeApplicationSession,type Account } from "@/lib/api";
import { ApiError, invalidateSessionRequests, observeSession, withAbort } from "@/lib/auth-transport";
import { isInvalidSession } from "@/lib/auth-failure";
import { describeApiError, timedSignal } from "@/lib/lifecycle";
import { Dialog } from "./ui";
import Image from "next/image";
import { GoogleSignInButton } from "./GoogleSignIn";

type AccountState={account:Account|null;loading:boolean;refresh:()=>Promise<void>;maintain:()=>Promise<void>;logout:()=>Promise<void>};
const Context=createContext<AccountState>({account:null,loading:false,refresh:async()=>{},maintain:async()=>{},logout:async()=>{}});
export function useAccount(){return useContext(Context);}
export function AccountProvider({children}:{children:ReactNode}){
  const pathname=usePathname(),router=useRouter();
  const [account,setAccount]=useState<Account|null>(null),[loading,setLoading]=useState(true),[error,setError]=useState<string|null>(null),[exhausted,setExhausted]=useState(false);
  const [unavailable,setUnavailable]=useState(false);
  const [workspaceKey,setWorkspaceKey]=useState(0);
  const request=useRef<AbortController|null>(null);
  const maintenance=useRef<Promise<void>|null>(null);
  const signingOut=useRef(false);
  const verifiedSession=useRef<string|null>(null);

  const clearIdentity=useCallback(()=>{
    request.current?.abort();
    invalidateSessionRequests();
    verifiedSession.current=null;
    clearAccountWorkspace();
    setAccount(null);setLoading(false);setUnavailable(false);setExhausted(false);
    setWorkspaceKey(key=>key+1);
  },[]);

  const load=useCallback(async(explicit:boolean)=>{
    request.current?.abort();
    const active=new AbortController();
    request.current=active;
    try {
      const claimsResult: Awaited<ReturnType<ReturnType<typeof browserAuth>["auth"]["getClaims"]>> =
        await withAbort(browserAuth().auth.getClaims(),timedSignal(active.signal,10000));
      const {data,error:claimsError}=claimsResult;
      if(active.signal.aborted)return;
      if(claimsError) {
        if(isInvalidSession(claimsError)) {
          clearIdentity();
          setError("Your session expired. Sign in again.");
          if(explicit)throw new ApiError(401,"Your session expired. Sign in again.");
          return;
        }
        throw new ApiError(503,"Sign-in verification is temporarily unavailable.");
      }
      const claims=data?.claims;
      const id=claims?.sub;
      if(!claims || typeof id!=="string" || !id) {clearIdentity();setError(null);return;}
      const session=typeof claims.session_id==="string"?claims.session_id:id;
      if(sessionStorage.getItem("creatorlens_account")!==id || (verifiedSession.current!==null && verifiedSession.current!==session)){
        clearAccountWorkspace();sessionStorage.setItem("creatorlens_account",id);
        setAccount(null);setExhausted(false);setWorkspaceKey(key=>key+1);
      }
      verifiedSession.current=session;
      const signal=timedSignal(active.signal,30000);
      const value=await (explicit?refreshAccount(signal):getAccount(signal));
      if(active.signal.aborted)return;
      if(value.id!==id){
        clearIdentity();
        setUnavailable(true);
        const mismatch=new ApiError(503,"Account identity could not be verified.");
        setError(mismatch.message);
        if(explicit)throw mismatch;
        return;
      }
      setAccount(value);setError(null);setUnavailable(false);
    }catch(e){
      if(!active.signal.aborted){
        if(isInvalidSession(e))clearIdentity();
        else if(!explicit) {
          setUnavailable(true);
          setError(describeApiError(e,"Account information is temporarily unavailable."));
        }
      }
      if(explicit)throw e;
    }finally{
      if(request.current===active && !active.signal.aborted){request.current=null;setLoading(false);}
    }
  },[clearIdentity]);
  const refresh=useCallback(async()=>{if(!signingOut.current && !maintenance.current)await load(false);},[load]);
  const maintain=useCallback(()=>{
    if(maintenance.current)return maintenance.current;
    const task=load(true).finally(()=>{if(maintenance.current===task)maintenance.current=null;});
    maintenance.current=task;
    return task;
  },[load]);
  useEffect(()=>{
    let cancelled=false;
    const timer=setTimeout(()=>void refresh(),0);
    let client:ReturnType<typeof browserAuth>;
    try{client=browserAuth();}catch{return ()=>clearTimeout(timer);}
    const {data}=client.auth.onAuthStateChange((event:import("@supabase/supabase-js").AuthChangeEvent,session:import("@supabase/supabase-js").Session|null)=>{
      if(signingOut.current)return;
      observeSession(session?.access_token??null);
      if(event==="SIGNED_OUT"){clearIdentity();setError(null);return;}
      if(session?.user?.id && session.user.id!==sessionStorage.getItem("creatorlens_account")){
        clearIdentity();maintenance.current=null;observeSession(session.access_token);setLoading(true);
      }
      setTimeout(()=>{if(!cancelled)void refresh();},0);
    });
    const expired=()=>{clearIdentity();setError("Your session expired. Sign in again.");};
    const quota=()=>setExhausted(true);
    window.addEventListener("creatorlens_session_expired",expired);window.addEventListener("creatorlens_quota_exhausted",quota);
    return ()=>{cancelled=true;request.current?.abort();clearTimeout(timer);data.subscription.unsubscribe();window.removeEventListener("creatorlens_session_expired",expired);window.removeEventListener("creatorlens_quota_exhausted",quota);};
  },[refresh,clearIdentity]);
  async function logout(){
    signingOut.current=true;
    clearIdentity();
    // Revoke this application's session first. If unavailable, still clear browser credentials;
    // backend revocation failure is shown rather than claiming immediate remote invalidation.
    let revoked=false;
    try{await revokeApplicationSession();revoked=true;}catch{setError("Server session revocation could not be confirmed.");}
    let signedOut=false;
    try{const {error}=await browserAuth().auth.signOut();signedOut=!error;}
    catch{signedOut=false;}
    finally{clearIdentity();signingOut.current=false;}
    if(!signedOut || !revoked){setError("Workspace cleared; sign-out could not be fully confirmed. Please retry.");return;}
    router.replace("/");router.refresh();
  }
  const isPublic=pathname==="/" || pathname.startsWith("/auth/") || pathname==="/login";
  return <Context.Provider value={{account,loading,refresh,maintain,logout}}>
    {!isPublic && loading ? <main className="page-container" role="status">Restoring your session...</main> : !isPublic && !account ? <main className="page-container"><h1 className="text-2xl font-semibold">{unavailable?"Workspace temporarily unavailable":"Sign in to your workspace"}</h1><p className="mt-3" role="alert">{error??"Continue with Google to access your own analyses."}</p>{unavailable?<button className="button-secondary mt-5" onClick={()=>void refresh()}>Check again</button>:<GoogleSignInButton className="button-primary mt-5"/>}</main> : <div key={`${account?.id??"public"}:${workspaceKey}`}>{!isPublic&&unavailable&&error&&<p className="auth-status-notice" role="status">{error} <button className="source-link" onClick={()=>void refresh()}>Check again</button></p>}{children}</div>}
    {isPublic&&error&&<p className="auth-status-notice" role="alert">{error}</p>}
    <FreeAnalysisLimitDialog open={exhausted} onClose={()=>setExhausted(false)}/>
  </Context.Provider>;
}
export function AccountMenu(){
  const {account,loading,logout}=useAccount();
  const [busy,setBusy]=useState(false),[photoFailed,setPhotoFailed]=useState(false);
  const menu=useRef<HTMLDetailsElement>(null),pending=useRef(false);
  useEffect(()=>{
    const close=(event:PointerEvent)=>{if(menu.current&&!menu.current.contains(event.target as Node))menu.current.open=false;};
    document.addEventListener("pointerdown",close);
    return ()=>document.removeEventListener("pointerdown",close);
  },[]);
  if(loading)return <span role="status" className="muted text-sm">Restoring session...</span>;
  if(!account)return <GoogleSignInButton className="button-secondary">Sign in</GoogleSignInButton>;
  const name=account.display_name?.trim()||account.email?.split("@")[0]||"Your account";
  const initials=name.split(/\s+/).slice(0,2).map(word=>Array.from(word)[0]).join("").toUpperCase();
  let photo:string|undefined;
  try {const url=new URL(account.avatar_url??"");if(url.protocol==="https:"&&(url.hostname==="googleusercontent.com"||url.hostname.endsWith(".googleusercontent.com")))photo=url.href;}catch{}
  async function signOut(){
    if(pending.current)return;
    pending.current=true;setBusy(true);
    try{await logout();}finally{pending.current=false;setBusy(false);}
  }
  return <details className="profile-menu" ref={menu} onKeyDown={event=>{if(event.key==="Escape"){event.preventDefault();if(menu.current){menu.current.open=false;menu.current.querySelector("summary")?.focus();}}}} onBlur={event=>{if(!event.currentTarget.contains(event.relatedTarget as Node)&&menu.current)menu.current.open=false;}}>
    <summary className="profile-trigger" aria-label={`Account for ${name}`}><span className="profile-avatar">{photo&&!photoFailed?<Image src={photo} alt="" width={36} height={36} unoptimized referrerPolicy="no-referrer" onError={()=>setPhotoFailed(true)}/>:initials}</span><span className="profile-trigger-name">{name}</span><svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="m6 9 6 6 6-6"/></svg></summary>
    <div className="profile-dropdown">
      <div className="profile-identity"><strong>{name}</strong>{account.email&&<span>{account.email}</span>}</div>
      <Link href="/workspace" className="profile-workspace" onClick={()=>{if(menu.current)menu.current.open=false;}}>Workspace</Link>
      <p className="profile-allowance">{account.usage.available} of {account.usage.granted} analyses available</p>
      <button type="button" className="profile-signout" disabled={busy} onClick={()=>void signOut()}>{busy?"Signing out...":"Sign out"}</button>
    </div>
  </details>;
}

export function FreeAnalysisLimitDialog({open,onClose}:{open:boolean;onClose:()=>void}){
  return <Dialog open={open} onClose={onClose} title="Free analysis limit reached"><p>You&apos;ve used your available free comparisons. Your existing analyses remain available. Subscription plans are coming soon.</p><button className="button-secondary mt-4" onClick={onClose}>View existing analyses</button></Dialog>;
}

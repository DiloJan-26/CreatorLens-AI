"use client";
import { AccountMenu,useAccount } from "./AccountProvider";
import { EngineeringIndicator } from "./EngineeringAccess";
import { WorkspaceEntry } from "./WorkspaceEntry";
import Link from "next/link";
import Image from "next/image";
import { usePathname, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState, type ReactNode } from "react";
import { Dialog, Icon } from "./ui";
const creatorLinks = [
  { href: "/analyze", label: "Compare", icon: "compare" },
  { href: "/analyze#insights", label: "Insights", icon: "chart" },
  { href: "/analyze#evidence", label: "Evidence", icon: "evidence" },
  { href: "/chat", label: "AI Assistant", icon: "chat" },
];
const engineerLinks = [
  { href: "/evaluations", label: "RAG Evaluation", icon: "shield" },
  { href: "/dashboard", label: "LLM Observability", icon: "chart" },
];
function ComparisonObservabilityLink({onClick}: {onClick: () => void}) {
  const project = useSearchParams().get("project");
  const query = new URLSearchParams({scope: "comparison"});
  if (project) query.set("project", project);
  return <Link className="rail-link" href={`/dashboard?${query}`} onClick={onClick}>
    <Icon name="chart"/>LLM Observability
  </Link>;
}

function Brand() {
  return (
    <Link href="/" className="brand" aria-label="CreatorLens AI home">
      <Image
        src="/Logo/Logo.png"
        alt=""
        width={33}
        height={33}
        className="brand-mark"
        priority
      />
      <span>
        CreatorLens<span className="brand-ai"> AI</span>
      </span>
    </Link>
  );
}
export function AppNavbar({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const { account } = useAccount();
  const [drawer, setDrawer] = useState(false);
  const [section, setSection] = useState("");
  useEffect(() => {
    const sync = () => setSection(window.location.hash);
    const timer = window.setTimeout(sync, 0);
    window.addEventListener("hashchange", sync);
    window.addEventListener("popstate", sync);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("hashchange", sync);
      window.removeEventListener("popstate", sync);
    };
  }, [pathname]);
  const isCurrent = (href: string) => {
    if (href.includes("#"))
      return (
        pathname === "/analyze" && section === href.slice(href.indexOf("#"))
      );
    return (
      pathname === href &&
      !(href === "/analyze" && ["#insights", "#evidence"].includes(section))
    );
  };
  const publicPage = pathname === "/" || pathname === "/login" || pathname.startsWith("/auth/");
  const homeLink = (
    <Link
      href="/"
      className="rail-link rail-home"
      aria-current={publicPage ? "page" : undefined}
      onClick={() => setDrawer(false)}
    >
      <Icon name="home" /> Home
    </Link>
  );
  const navigation = (
    <nav aria-label="Workspace navigation">
      <Link href="/workspace" className="rail-link" aria-current={pathname==="/workspace"?"page":undefined} onClick={()=>setDrawer(false)}><Icon name="home"/>Analyses</Link>
      <p className="nav-group-label">Workspace</p>
      {creatorLinks.map((l) => (
        <Link
          key={l.href}
          href={l.href}
          className="rail-link"
          aria-current={isCurrent(l.href) ? "page" : undefined}
          onClick={(event) => {
            setDrawer(false);
            if (
              pathname === "/analyze" &&
              l.href.startsWith("/analyze") &&
              !event.ctrlKey &&
              !event.metaKey &&
              !event.shiftKey &&
              !event.altKey
            ) {
              event.preventDefault();
              window.history.pushState(null, "", l.href);
              window.dispatchEvent(new HashChangeEvent("hashchange"));
            }
          }}
        >
          <Icon name={l.icon} />
          {l.label}
        </Link>
      ))}
      <div className="engineering-nav-heading"><p className="nav-group-label engineering-label">Engineering</p><EngineeringIndicator/></div>
      {engineerLinks.map((l) => l.href === "/dashboard" && (pathname === "/analyze" || pathname === "/chat") ? (
        <Suspense key={l.href} fallback={<Link href="/dashboard?scope=comparison" className="rail-link" onClick={()=>setDrawer(false)}><Icon name="chart"/>LLM Observability</Link>}>
          <ComparisonObservabilityLink onClick={()=>setDrawer(false)}/>
        </Suspense>
      ) : (
        <Link
          key={l.href}
          href={l.href}
          className="rail-link"
          aria-current={pathname === l.href ? "page" : undefined}
          onClick={() => setDrawer(false)}
        >
          <Icon name={l.icon} />
          {l.label}
        </Link>
      ))}
    </nav>
  );
  const active = [...creatorLinks, ...engineerLinks].find((l) =>
    isCurrent(l.href),
  );
  return (
    <>
      <a href="#main-content" className="skip-link">
        Skip to content
      </a>
      {publicPage ? (
        <header className="public-header">
          <div className="public-header-inner">
            <Brand />
            <nav className="public-links" aria-label="Public navigation">
              <Link href="/#product">Product</Link>
              <Link href="/#how-it-works">How it works</Link>
              <Link href="/#features">Features</Link>
              <Link href="/evaluations">Engineering</Link>
            </nav>
            <div className="header-actions">
              {account ? <AccountMenu/> : <WorkspaceEntry className="button-secondary public-signin">Sign in</WorkspaceEntry>}
              <WorkspaceEntry className="button-primary public-getstarted" signedInLabel={<>Go to Workspace <Icon name="arrow" size={16}/></>}>Get started <Icon name="arrow" size={16}/></WorkspaceEntry>
              <button
                className="icon-button public-menu"
                onClick={() => setDrawer(true)}
                aria-label="Open navigation"
                aria-expanded={drawer}
              >
                <Icon name="menu" />
              </button>
            </div>
          </div>
        </header>
      ) : (
        <>
          <aside className="application-rail">
            <Brand />
            {navigation}
            {homeLink}
          </aside>
          <header className="workspace-header">
            <div className="flex items-center gap-3 min-w-0">
              <button
                className="icon-button workspace-menu"
                onClick={() => setDrawer(true)}
                aria-label="Open navigation"
                aria-expanded={drawer}
              >
                <Icon name="menu" />
              </button>
              <span className="breadcrumb-group">
                {pathname === "/evaluations" || pathname === "/dashboard"
                  ? "Engineering"
                  : "Workspace"}
              </span>
              <span className="muted" aria-hidden="true">
                /
              </span>
              <span className="truncate">{active?.label ?? (pathname==="/workspace"?"Analyses":"CreatorLens")}</span>
            </div>
            <div className="header-actions">
              <AccountMenu />
            </div>
          </header>
        </>
      )}
      <div
        id="main-content"
        tabIndex={-1}
        className={publicPage ? "public-content" : "application-content"}
      >
        {children}
      </div>
      <Dialog
        open={drawer}
        onClose={() => setDrawer(false)}
        title="CreatorLens AI"
        drawer
      >
        <div className="drawer-navigation">
          {navigation}
          {publicPage && (
            <div className="drawer-actions">
              <AccountMenu/>
              <WorkspaceEntry signedInLabel={<>Go to Workspace <Icon name="arrow" size={16}/></>}>Get started <Icon name="arrow" size={16}/></WorkspaceEntry>
            </div>
          )}
          {homeLink}
        </div>
      </Dialog>

    </>
  );
}

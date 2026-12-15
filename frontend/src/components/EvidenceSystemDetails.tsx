"use client";

import { useEffect, useState } from "react";
import { getProjectEvidenceChunks } from "@/lib/api";
import { describeApiError, timedSignal } from "@/lib/lifecycle";
import type { ContentItem, StoredEvidenceChunk, VectorIndexStatus } from "@/types/project";
import { RetrievalTestPanel, evidenceBelongsToContent } from "./RetrievalTestPanel";
import { AssistantLinkBar } from "./AssistantLinkBar";
import { MetadataAvailabilityPanel } from "./MetadataAvailabilityPanel";
import { Icon, Notice } from "./ui";

export function EvidenceSystemDetails({ projectId, contents }: {
  projectId: string; contents: ContentItem[];
}) {
  const [library, setLibrary] = useState<StoredEvidenceChunk[] | null>(null);
  const [indexStatus, setIndexStatus] = useState<VectorIndexStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const indexReady = indexStatus === "ready";
  const statusLabel = indexStatus === "reindex_required" ? "Reindex required"
    : indexStatus === "unavailable" || error ? "Search unavailable"
    : indexReady ? "Search ready"
    : indexStatus === "pending" ? "Indexing pending" : "Checking index";
  function refreshIndex() {
    setIndexStatus(null);
    setAttempt(count => count + 1);
  }

  useEffect(() => {
    const controller = new AbortController();
    getProjectEvidenceChunks(projectId, timedSignal(controller.signal)).then(data => {
      if (data.project_id !== projectId) throw new Error("Evidence does not match this comparison.");
      if (!controller.signal.aborted) {
        setLibrary(data.chunks.filter(chunk => chunk.project_id === projectId && evidenceBelongsToContent(chunk, contents)));
        setIndexStatus(data.vector_index_status ?? "unavailable");
        setError(null);
      }
    }).catch(error => {
      if (!controller.signal.aborted) {
        setIndexStatus(null);
        setError(describeApiError(error, "Could not load evidence."));
      }
    });
    return () => controller.abort();
  }, [projectId, attempt, contents]);
  return <div className="evidence-explorer">
    <div className="evidence-library-status">
      <span className="evidence-icon"><Icon name="evidence" size={22}/></span>
      <div><h2>Evidence library</h2><p className="muted">{library ? `${library.length} stored passages` : error ? "Source passages could not be loaded" : "Loading source passages..."}</p></div>
      <span className={`evidence-status ${indexReady ? "is-ready" : ""}`}>{statusLabel}</span>
    </div>
    {(indexStatus === "reindex_required" || indexStatus === "unavailable") && !error &&
      <button className="source-link" onClick={refreshIndex}>Refresh index status</button>}
    {error && <Notice tone="error">{error} <button className="source-link" onClick={refreshIndex}>Retry</button></Notice>}
    <RetrievalTestPanel projectId={projectId} indexReady={indexReady} indexStatus={indexStatus} contents={contents}/>
    <MetadataAvailabilityPanel projectId={projectId} contents={contents}/>
    <AssistantLinkBar projectId={projectId}/>
  </div>;
}

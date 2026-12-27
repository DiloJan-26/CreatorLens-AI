import type { StructuredAnswerPayload, StructuredEvidenceItem, StructuredRecommendationItem } from "@/types/project";
import { PlatformIcon } from "./PlatformIcon";
import { Icon } from "./ui";

export function StructuredAnswerCard({ payload }: { payload: StructuredAnswerPayload }) {
  const { answer } = payload;
  const explanation = (answer.explanation ?? []).filter(point => point.text.trim());
  const keyReasons = (answer.answer_type === "comparison" ? answer.key_reasons : []).filter(reason => reason.trim());
  const limitations = Array.from(new Set(answer.limitations.map(note => note.trim()).filter(Boolean)));
  const warnings = payload.warnings.filter(warning => warning.trim());
  const evidence = answer.evidence.filter((item, index, all) =>
    index === all.findIndex(other => (item.evidence_id ? other.evidence_id === item.evidence_id :
      other.slot === item.slot && other.source_type === item.source_type && other.excerpt === item.excerpt)));
  const observations = answer.answer_type === "comparison" && answer.evidence_status === "source_observations";
  const facts = <>
    {answer.answer_type === "comparison" ? <>
      <h3 className="chat-answer-title">{observations ? "What the evidence shows" : decisionTitle(answer.winner, answer.decision_status)}</h3>
      {!observations && <p className="muted text-xs">{objectiveLabel(answer.objective)}</p>}
      {keyReasons.length > 0 && <ul className="chat-answer-reasons">{keyReasons.slice(0, 4).map((reason, i) => <li key={i}>{reason}</li>)}</ul>}
      {keyReasons.length > 4 && <details className="chat-answer-disclosure"><summary>More findings</summary><ul className="chat-answer-reasons">{keyReasons.slice(4).map((reason, i) => <li key={i}>{reason}</li>)}</ul></details>}
    </> : answer.answer_type === "metric" ? <>
      <p className="chat-answer-summary">{answer.summary}</p>
      {answer.metrics.length > 0 && <dl className="chat-answer-metrics">{answer.metrics.map((metric, i) => <div key={i}>
        <dt>{slotLabel(metric.slot)} · {metric.name.replaceAll("_", " ")}</dt>
        <dd>{metric.availability === "confirmed" && metric.value != null ? typeof metric.value === "number" ? metric.value.toLocaleString(undefined, { maximumFractionDigits: 4 }) : metric.value : "Unavailable"}</dd>
      </div>)}</dl>}
    </> : <p className="chat-answer-summary">{answer.summary}</p>}
  </>;

  return <div className="structured-answer chat-answer" data-answer-type={answer.answer_type}>
    {explanation.length > 0 ? <>
      <section className="chat-answer-explanation" aria-label="AI explanation">
        <p className="chat-answer-caption">Source-linked interpretation</p>
        {explanation.map((point, i) => <p key={i}>{point.text}<span className="chat-answer-references" aria-label="Supporting source numbers"> {point.citation_labels.map(label => evidence.findIndex(item => item.citation_label === label) + 1).filter(n => n > 0).map(n => `[${n}]`).join(" ")}</span></p>)}
      </section>
      <details className="chat-answer-disclosure"><summary>{observations ? "Source findings" : "Verified facts"}</summary>{facts}</details>
    </> : <section className="structured-answer-body">{facts}</section>}

    {answer.answer_type !== "metric" && <Recommendations recommendations={answer.recommendations} />}
    {answer.answer_type === "recommendation" && answer.hypothetical_draft && <section className="chat-draft"><h4>Suggested draft</h4><p>{answer.hypothetical_draft.text}</p><span className="muted text-xs">Hypothetical wording to test.</span></section>}

    {evidence.length > 0 ? <EvidenceSummary evidence={evidence} /> : <p className="muted text-xs">No supporting sources were returned.</p>}
    {limitations.length > 0 && <details className="chat-answer-disclosure"><summary>Evidence limits ({limitations.length})</summary><ul className="chat-answer-reasons">{limitations.map((limitation, i) => <li key={i}>{limitation}</li>)}</ul></details>}
    {(payload.fallback_used || warnings.length > 0) && <details className="chat-answer-disclosure chat-answer-checks"><summary>{explanation.length ? "Some generated claims were omitted" : "Using verified findings"}</summary><ul className="chat-answer-reasons">{(warnings.length ? warnings : ["A source-limited answer was returned."]).map((warning, i) => <li key={i}>{warning}</li>)}</ul></details>}
  </div>;
}

function Recommendations({ recommendations }: { recommendations: StructuredRecommendationItem[] }) {
  if (!recommendations.length) return null;
  return <section className="chat-answer-actions"><h4>What to test</h4><ol>{recommendations.map((item, i) => <li key={item.recommendation_id ?? i}>
    <div className="chat-action-heading"><span>{item.target_slot ? slotLabel(item.target_slot) : "Suggested experiment"}</span><span className={`priority priority-${item.priority}`}>{item.priority} priority</span></div>
    <p className="font-semibold">{item.recommendation}</p>
    <p>{item.rationale}</p>
    {item.experiment && item.experiment.trim() !== item.recommendation.trim() && <p>{item.experiment}</p>}
    {item.limitation && <p className="muted text-xs">{item.limitation}</p>}
  </li>)}</ol></section>;
}

function EvidenceSummary({ evidence }: { evidence: StructuredEvidenceItem[] }) {
  return <details className="evidence-summary chat-answer-disclosure">
    <summary><Icon name="shield" size={16} /> Supporting evidence ({evidence.length})<span className="chat-disclosure-chevron"><Icon name="chevron" size={14}/></span></summary>
    <ol className="chat-source-list">{evidence.map((item, i) => <li key={item.evidence_id ?? `${item.citation_label}-${i}`}>
      <details className="chat-source">
        <summary><span className="chat-source-number">{i + 1}</span>{item.platform && <PlatformIcon platform={item.platform} size={14} />}<span>{item.slot ? slotLabel(item.slot) : "Source"} · {sourceLabel(item.source_type)}{item.start_time != null && item.end_time != null ? ` · ${item.start_time.toFixed(2)}–${item.end_time.toFixed(2)}s` : ""}</span></summary>
        {item.citation_label.trim() && <p className="muted text-xs chat-source-id">{item.citation_label}</p>}
        {item.claim !== "Authoritative stored evidence for this project/content snapshot." && <p>{item.claim}</p>}
        {item.excerpt && <blockquote className="chat-source-excerpt">{item.excerpt}</blockquote>}
      </details>
    </li>)}</ol>
  </details>;
}

function sourceLabel(type?: string | null) {
  return ({ metadata: "Public metrics", opening: "Opening passage", hook: "Opening passage", transcript: "Transcript", description: "Description" } as Record<string, string>)[type ?? ""] ?? "Evidence";
}
function slotLabel(slot: "content_1" | "content_2") { return slot === "content_1" ? "Content 1" : "Content 2"; }
function objectiveLabel(objective?: string | null) {
  return ({ reach: "Reach", engagement: "Like rate", comment_rate: "Comment rate", audience_efficiency: "Audience efficiency", creative_quality: "Hook & Message Insights", balanced: "Independent performance signals" } as Record<string, string>)[objective ?? ""] ?? "Available evidence";
}
function decisionTitle(winner: string, status?: string | null) {
  if (status === "incomparable") return "These measurements aren’t directly comparable";
  return ({ content_1: "Content 1 leads this metric", content_2: "Content 2 leads this metric", tie: "The results are closely matched", insufficient_evidence: "Available findings" } as Record<string, string>)[winner];
}

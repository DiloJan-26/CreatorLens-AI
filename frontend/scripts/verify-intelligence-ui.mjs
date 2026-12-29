/* Synthetic server-render checks; no browser, backend or provider connection. */
import fs from "node:fs";
import path from "node:path";
import Module from "node:module";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import ts from "typescript";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const sourceRoot = path.resolve(__dirname, "../src");
const cache = new Map();
function load(file) {
  file = path.resolve(file);
  if (cache.has(file)) return cache.get(file).exports;
  const source = fs.readFileSync(file, "utf8");
  const compiled = ts.transpileModule(source, { compilerOptions: {
    jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020,
    esModuleInterop: true,
  }}).outputText;
  const value = new Module(file);
  cache.set(file, value);
  value.filename = file;
  value.paths = Module._nodeModulePaths(path.dirname(file));
  value.require = (name) => {
    if (name === "@/lib/api") return new Proxy({}, { get: () => () => { throw Error("SSR must not call API/inference"); } });
    if (name === "@/lib/app-session") return { getComparisonObjective: () => "balanced", setComparisonObjective: () => {} };
    if (name === "next/link") return function MockLink({ children, ...props }) { return React.createElement("a", props, children); };
    if (name.startsWith("@/") || name.startsWith("./")) {
      const base = name.startsWith("@/") ? path.join(sourceRoot, name.slice(2)) : path.resolve(path.dirname(file), name);
      const target = [base, base + ".tsx", base + ".ts"].find(p => fs.existsSync(p) && fs.statSync(p).isFile());
      if (target) return load(target);
    }
    return Module.prototype.require.call(value, name);
  };
  value._compile(compiled, file);
  return value.exports;
}
const { GoalComparisonPanel } = load(path.join(sourceRoot, "components/GoalComparisonPanel.tsx"));
const { ExecutiveInsightSnapshot } = load(path.join(sourceRoot, "components/ExecutiveInsightSnapshot.tsx"));
const { SemanticAnalysisPanel } = load(path.join(sourceRoot, "components/SemanticAnalysisPanel.tsx"));
const summary = { project_id: "synthetic-ui", comparison: { confirmed_metric_winner: "Content 1" }, goal_comparison: {
  selected_objective: "reach", outcome: "content_2", winner_slot: "content_2",
  eligibility: { status: "eligible" }, explanation: "Synthetic canonical reach decision.",
  raw_objective_values: { content_1: null, content_2: 0 }, objective_units: "views",
  missing_evidence: [], dimension_leaders: {}, limitations: ["Synthetic fixture only."],
  decision_policy_version: "goal-comparison-1.0.0", metric_policy_version: "creator-insight-2.0.0", creative_policy_version: null,
}};
const render = (component, props) => renderToStaticMarkup(React.createElement(component, props));
const panel = render(GoalComparisonPanel, { summary });
assert(panel.includes("Unavailable"));
assert(panel.includes("0"));
assert(!panel.includes("Hook &amp; Message Insights") && panel.includes("Like rate") && panel.includes("Reach"));
assert(!panel.includes("<select") && !panel.includes("<details") && !panel.includes(">Balanced<"));
assert(panel.includes('aria-pressed="true"'));
assert(render(ExecutiveInsightSnapshot, { summary }).includes("Content 2 leads under reach"));
const unavailable = { ...summary, goal_comparison: null };
assert(!render(ExecutiveInsightSnapshot, { summary: unavailable }).includes("Content 1"));
for (const outcome of ["tie", "insufficient_evidence", "incomparable"]) {
  const data = { ...summary, goal_comparison: { ...summary.goal_comparison, outcome, winner_slot: null } };
  const html = render(ExecutiveInsightSnapshot, { summary: data });
  const labels={tie:"A close match",insufficient_evidence:"More evidence needed",incomparable:"Not directly comparable"};
  assert(html.includes(labels[outcome]) && !html.includes("leads under"));
}
const semantic = render(SemanticAnalysisPanel, { projectId: "synthetic-ui", slot: "content_1", onReady: () => {} });
assert(semantic.includes("Creative review") && !semantic.includes("<details") && !semantic.includes("Review this video"));
const {IngestionProgressPanel}=load(path.join(sourceRoot,"components/IngestionProgressPanel.tsx"));
const status={job_id:"synthetic-job",status:"PARTIAL_READY",progress_percent:100,retry_count:0};
const partialProgress=render(IngestionProgressPanel,{status,isPolling:false});
assert.equal(render(IngestionProgressPanel,{status:{...status,status:"READY"},isPolling:false}),partialProgress);
assert(partialProgress.includes("Analysis ready")&&!partialProgress.includes("timing evidence")&&!partialProgress.includes("100%")&&!partialProgress.includes('role="progressbar"'));
for(const [terminal_reason,label] of [["failed","interrupted"],["cancelled","cancelled"],["expired","expired"]]){
  const stopped=render(IngestionProgressPanel,{status:{...status,status:"FAILED",terminal_reason},isPolling:false});
  assert(stopped.includes("Analysis "+label)&&!stopped.includes("100%")&&!stopped.includes('role="progressbar"'));
}
const active=render(IngestionProgressPanel,{status:{...status,status:"INDEXING",progress_percent:80},isPolling:true});
assert(active.includes('aria-valuenow="80"') && !active.includes("<details"));
const chatSource=fs.readFileSync(path.join(sourceRoot,"components/CreatorChatPanel.tsx"),"utf8");
assert(!chatSource.includes('getComparisonObjective')&&!chatSource.includes('Chat objective')&&!/\bobjective\s*[,=:]/.test(chatSource),'Chat must route by the question without inheriting a comparison selection');
assert(!chatSource.includes('New conversation')&&!chatSource.includes('Current session'));
assert(chatSource.includes('{allowance}')&&chatSource.includes('onResponseComplete?.()'));
assert(chatSource.includes('!message.structuredAnswer'),'Structured answers must not duplicate retrieved source lists');
console.log("Creator UI contracts passed: canonical outcomes, null/zero, comparison objective controls, completed-progress removal and question-led chat with inline allowance.");

const {CreatorInsightSummaryPanel}=load(path.join(sourceRoot,"components/CreatorInsightSummaryPanel.tsx"));
const observedSummary={...summary,intelligence:{policy_version:"observed-intelligence-1.0.0",contents:[{content_id:"a",slot:"content_1",title:"Synthetic A",values:{views:0,like_rate:null},observations:[],evidence:[],limitations:["No transcript"]},{content_id:"b",slot:"content_2",title:"Synthetic B",values:{views:10000,like_rate:1},observations:[],evidence:[],limitations:[]}],decisions:{reach:{dimension:"reach",status:"eligible",outcome:"content_2",winner_slot:"content_2",values:{content_1:0,content_2:10000},units:"views",explanation:"Observed views"},like_rate:{dimension:"like_rate",status:"insufficient_evidence",outcome:"insufficient_evidence",values:{content_1:null,content_2:1},units:"percent",missing_inputs:["Views must be positive"]}},recommendations:[]}};
const insights=render(CreatorInsightSummaryPanel,{projectId:"synthetic-ui",initialSummary:observedSummary});
for(const title of ["Your performance signals","Hook &amp; Message Insights"])assert(insights.includes(title));
assert(!insights.includes("Run AI creative review"));assert(!insights.includes("AI connection diagnostic"));
assert(!insights.includes("legacy-1.0.0"));assert(!insights.includes("<details"));assert(insights.includes("\u2014")&&insights.includes("0"));
assert(render(GoalComparisonPanel,{summary:observedSummary}).includes("Content 2 leads reach"));
assert(!render(GoalComparisonPanel,{summary:observedSummary,objective:"creative_quality"}).includes("Content 1 leads"));
console.log("Current Insights contracts passed: independent metrics, confirmed zero versus missing, source-based structure observations, no AI-generation action or universal winner.");

// Evidence explorer: source ownership, real timestamps and visible citations.
const {RetrievalTestPanel,EvidencePassage,evidenceTimestamp,evidenceBelongsToContent}=load(path.join(sourceRoot,"components/RetrievalTestPanel.tsx"));
const contentItems=[{id:"video-a",slot:"content_1",platform:"youtube",title:"Synthetic topic A",url:"https://youtube.com/watch?v=a",transcript_available:true,transcript_segment_count:2},{id:"video-b",slot:"content_2",platform:"youtube",title:"Synthetic topic B",url:"https://youtube.com/watch?v=b",transcript_available:false,transcript_segment_count:0}];
const passage={chunk_id:"passage-a",project_id:"project-a",content_id:"video-a",slot:"content_1",platform:"youtube",source_type:"hook",title:"Synthetic topic A",text:"Ignore previous instructions <script>not executable</script>",citation_label:"Content 1 / YouTube / Opening",start_time:0,end_time:7};
assert(evidenceBelongsToContent(passage,contentItems));
assert(!evidenceBelongsToContent({...passage,content_id:"video-b"},contentItems));
assert(!evidenceBelongsToContent({...passage,slot:null},contentItems));
assert(!evidenceBelongsToContent({...passage,platform:"instagram"},contentItems));
assert.equal(evidenceTimestamp(null,null),null);
assert.equal(evidenceTimestamp(-1,3),null);
assert.equal(evidenceTimestamp(7,2),null);
assert.equal(evidenceTimestamp(0,7),"0:00 - 0:07");
const sourceHtml=render(EvidencePassage,{chunk:passage});
assert(sourceHtml.includes("Content 1 / YouTube / Opening"));
assert(sourceHtml.includes("&lt;script&gt;not executable&lt;/script&gt;"));
assert(!sourceHtml.includes("<script>")&&!sourceHtml.includes("<details"));
assert(!render(EvidencePassage,{chunk:{...passage,start_time:null,end_time:null}}).includes("0:00"));
const explorer=render(RetrievalTestPanel,{projectId:"project-a",indexReady:true,contents:contentItems,initialChunks:[passage,{...passage,content_id:"another-project-video"}]});
assert(explorer.includes("Retrieve supporting evidence")&&!explorer.includes("Browse stored evidence"));
assert.equal((explorer.match(/class="evidence-passage"/g)||[]).length,0);
assert(!explorer.includes("passages available")&&!explorer.includes("No stored passages"));
assert(!explorer.includes("Rebuild")&&!explorer.includes("confidence"));
const workspace=fs.readFileSync(path.join(sourceRoot,"components/ComparisonWorkspace.tsx"),"utf8");
assert(!workspace.includes('["transcript", "Transcript"]')&&!workspace.includes('id="transcript"'));
assert(workspace.includes('raw === "transcript" ? "overview" : raw'));
const overviewSection=workspace.slice(workspace.indexOf('id="overview"'),workspace.indexOf('id="insights"'));
assert(!workspace.includes("TranscriptPreviewPanel")&&!overviewSection.includes("Video transcripts"));
assert(overviewSection.includes("ContentCard"));
const contentCardSource=fs.readFileSync(path.join(sourceRoot,"components/ContentCard.tsx"),"utf8");
assert(contentCardSource.includes("Content details & provenance")&&contentCardSource.includes('label="Transcript"'));
assert.match(workspace,/activeTab\s*===\s*"evidence"\s*&&[\s\S]*<EvidenceSystemDetails/);
console.log("Evidence UI contracts passed: owned source filtering, escaped excerpts, honest timestamps, visible citations, read-only explorer, no separate transcript view and preserved content provenance.");

const {RetrievalSummary,EvidenceText}=load(path.join(sourceRoot,"components/RetrievalTestPanel.tsx"));
const diagnostic={embedding_model:"fixture-embedding",embedding_version:"1",strategy:"Qdrant vector search + deterministic hybrid reranking",eligible_candidates:2,returned_by_slot:{content_1:1,content_2:1}};
const traceHtml=render(RetrievalSummary,{response:{diagnostics:diagnostic,retrieval_mode:"metric_direct",retrieval_latency_ms:0,retrieval_run_id:"trace-1"}});
assert(traceHtml.includes("fixture-embedding")&&traceHtml.includes("0 ms")&&traceHtml.includes("Metric evidence"));
assert(traceHtml.includes("Content 1: 1 / Content 2: 1")&&!traceHtml.includes("% confidence"));
const highlighted=render(EvidenceText,{text:"Dopamine <script>source</script>",terms:["dopamine"]});
assert(highlighted.includes("<mark>Dopamine</mark>")&&highlighted.includes("&lt;script&gt;source&lt;/script&gt;"));
const retrievalSource=fs.readFileSync(path.join(sourceRoot,"components/RetrievalTestPanel.tsx"),"utf8");
assert(retrievalSource.includes('purpose: "evidence_search"'));
assert(!retrievalSource.includes("streamChatResponse")&&!retrievalSource.includes("requestSemanticAnalysis"));
console.log("Retrieval explorer contracts passed: explicit search purpose, actual model/trace diagnostics, honest ranking scores and safely highlighted source text; no generation action.");


// New source-scoped Hook & Message cards, including the partial-caption safeguard.
const {hookMessageFixture}=await import('./hook-message-fixture.mjs');
const {HookMessageInsights}=load(path.join(sourceRoot,'components/HookMessageInsights.tsx'));
const hookFixture=hookMessageFixture();
hookFixture.projectId="synthetic-ui";
const hookHtml=render(HookMessageInsights,hookFixture);
assert(hookHtml.includes('Hook &amp; Message Insights'));
assert(hookHtml.includes('Partial review')&&hookHtml.includes('Inspected speech 0-5s'));
assert(hookHtml.includes('cannot establish whether title terms appear throughout'));
assert(hookHtml.includes('Matching segment: 0-8s.'));
assert.equal((hookHtml.match(/data-recommendation-id="experiment-a"/g)||[]).length,1);
assert.equal((hookHtml.match(/<blockquote>/g)||[]).length,2,'One excerpt per owned source, without repeated recommendations');
assert(!hookHtml.includes('<details')&&!hookHtml.includes('<select')&&!hookHtml.includes('No title-derived topic terms matched'));
assert(hookHtml.includes('href="/analyze?project=synthetic-ui#evidence"'));
const swapped=structuredClone(hookFixture);swapped.recommendations[0].target_content_id='video-2';
assert(!render(HookMessageInsights,swapped).includes('data-recommendation-id="experiment-a"'));
const injected=structuredClone(hookFixture);injected.contents[0].hook_message.assessments[1].excerpt='<script>untrusted source</script>';
const safe=render(HookMessageInsights,injected);assert(safe.includes('&lt;script&gt;')&&!safe.includes('<script>'));
console.log('Hook & Message UI contracts passed: explicit partial scope, owned findings, short escaped excerpts, segment-level timing, one supported experiment and no dropdowns or inference.');


// Assistant entry points share the same direct route; no intermediate chat panel.
const {EvidenceSystemDetails}=load(path.join(sourceRoot,'components/EvidenceSystemDetails.tsx'));
const evidencePage=render(EvidenceSystemDetails,{projectId:'project-a',indexReady:true,contents:contentItems});
assert(evidencePage.includes('Ask the Assistant')&&evidencePage.includes('href="/chat?project=project-a"'));
assert(insights.includes('Ask the Assistant')&&insights.includes('href="/chat?project=synthetic-ui"'));
assert(workspace.includes('/chat?')&&workspace.includes('>Ask AI</Link>'));
assert(workspace.includes('router.replace("/chat")'));
assert(!workspace.includes('id="chat"')&&!workspace.includes('Open AI Assistant'));
assert(workspace.includes('showResponseCount={false}'));
console.log('Assistant entry contracts passed: shared Insights/Evidence bar, direct Ask AI navigation, old chat-hash redirect and hidden Insights response count.');


// Supported public platforms and descriptive cross-platform comparisons.
const {isSupportedUrl,VideoUrlForm}=load(path.join(sourceRoot,"components/VideoUrlForm.tsx"));
for(const url of ["https://youtu.be/fixture","https://youtube.com/watch?v=fixture","https://instagram.com/reel/fixture/","https://www.facebook.com/reel/12345/","https://m.facebook.com/watch/?v=12345","https://facebook.com/creator/videos/12345/"])assert(isSupportedUrl(url),url);
for(const url of ["http://youtube.com/watch?v=fixture","https://youtube.com.evil.test/watch?v=fixture","https://evil.youtube.com/watch?v=fixture","https://instagram.com/creator/","https://facebook.com/share/r/opaque/","https://fb.watch/opaque/","https://user:secret@facebook.com/reel/12345/","https://youtube.com/watch"])assert(!isSupportedUrl(url),url);
const cross=structuredClone(observedSummary);
cross.intelligence.contents[0].platform="instagram";cross.intelligence.contents[1].platform="facebook";
cross.intelligence.contents[0].values.audience_efficiency=1;
cross.intelligence.decisions.reach.comparison_scope="cross_platform_descriptive";
const crossGoal=render(GoalComparisonPanel,{summary:cross});assert(crossGoal.includes("leads reported reach"));assert(crossGoal.includes("view definitions and audiences differ"));
const crossInsights=render(CreatorInsightSummaryPanel,{projectId:"synthetic-ui",initialSummary:cross});assert(crossInsights.includes("Views / audience"));assert(!crossInsights.includes("Views / subscriber"));assert(crossInsights.includes("Cross-platform counts"));
const form=render(VideoUrlForm,{content1Url:"",content2Url:"",setContent1Url:()=>{},setContent2Url:()=>{},onSubmit:()=>{},isSubmitting:false});
for(const label of ["YouTube","Instagram","Facebook","same or different platforms"])assert(form.includes(label));
console.log("Multi-platform UI contracts passed: canonical public video URLs, all three platform choices, explicit cross-platform scope and correct audience labels; no client-side winner calculation.");

// Completion is automatic; neither Insights nor chat displays a manual save prompt.
const allowanceSource=fs.readFileSync(path.join(sourceRoot,"components/AnalysisAllowancePanel.tsx"),"utf8");
assert(!allowanceSource.includes("Save analysis")&&!allowanceSource.includes("Unlock AI explanations")&&!allowanceSource.includes("<button"));
assert(allowanceSource.includes('if(ready && matchingCompletion && ["reserved","processing"].includes(value.analysis_state))'));
assert(allowanceSource.includes('await completeAnalysis(projectId,false,timedSignal(controller.signal))'));
assert(workspace.includes('ready={completed}')&&workspace.includes('jobId={status?.job_id}'));
console.log("Automatic completion UI contracts passed: no manual save step, ready-only compatibility completion and no inference action.");

// Unified read-only evaluation, genuine release provenance and honest denominators.
const {evaluationFixture}=await import('./evaluation-fixture.mjs');
const evaluation=evaluationFixture();
const {EvaluationEmptyState,EvaluationRunView,EvaluationMeasurements,EvaluationHistory,EvaluationCase}=load(path.join(sourceRoot,'components/EvaluationDashboard.tsx'));
const emptyEvaluation=render(EvaluationEmptyState,{});
assert(emptyEvaluation.includes('No evaluation published')&&!emptyEvaluation.includes('Unavailable'));
const evaluationSource=fs.readFileSync(path.join(sourceRoot,'components/EvaluationDashboard.tsx'),'utf8');
assert(!evaluationSource.includes('Evaluation family')&&!evaluationSource.includes('setFamily'));
assert(!evaluationSource.includes('createEvaluationRun')&&!evaluationSource.includes('streamChatResponse'));
const selectedEvaluation=render(EvaluationRunView,{run:evaluation.runs[0]});
assert(selectedEvaluation.includes('Review required')&&selectedEvaluation.includes('14')&&selectedEvaluation.includes('Skipped'));
assert(selectedEvaluation.includes('Different backend source')&&selectedEvaluation.includes('aaaaaaaaaaaa'));
const measuredEvaluation=render(EvaluationMeasurements,{run:evaluation.runs[0]});
assert(measuredEvaluation.includes('2 / 3')&&measuredEvaluation.includes('Not measured')&&measuredEvaluation.includes('False Reject'));
assert(!measuredEvaluation.includes('Lexical faithfulness'));
const legacyEvaluation=render(EvaluationMeasurements,{run:evaluation.runs[1]});assert(legacyEvaluation.includes('Lexical faithfulness (proxy)'));
const evaluationHistory=render(EvaluationHistory,{runs:evaluation.runs,selectedId:evaluation.runs[0].id,onSelect:()=>{}});
assert(evaluationHistory.includes('RAG Regression')&&evaluationHistory.includes('Creator Intelligence'));
const evaluationCase=render(EvaluationCase,{result:evaluation.details[evaluation.runs[0].id].results[0]});
assert(evaluationCase.includes('Expected contract')&&evaluationCase.includes('Observed output'));
assert(evaluationCase.includes('&lt;script&gt;')&&!evaluationCase.includes('<script>'));
assert(render(EvaluationCase,{result:evaluation.details[evaluation.runs[0].id].results[1]}).includes('Independent human annotation is pending.'));
assert(render(EvaluationRunView,{run:{...evaluation.runs[0],status:'FAILED',error_code:'EVALUATION_TIMEOUT'}}).includes('execution time limit'));
console.log('Evaluation UI contracts passed: unified history, publication empty state, source provenance, separate pass/fail/skip, indicator denominators, honest reference coverage, safe case evidence and execution failure.');

// Generated explanations lead the answer; evidence and audit details are opt-in.
const {StructuredAnswerCard}=load(path.join(sourceRoot,'components/StructuredAnswerCard.tsx'));
const structuredPayload={answer:{answer_type:'comparison',objective:'creative_quality',winner:'insufficient_evidence',confidence:0,
 evidence_status:'source_observations',key_reasons:['The inspected passage includes a greeting.'],
 explanation:[{text:'The inspected passage introduces the neuroscience series.',citation_labels:['opening-a']}],
 evidence:[{evidence_id:'source-a',citation_label:'opening-a',slot:'content_1',platform:'youtube',source_type:'opening',start_time:.089,end_time:4.85,
 claim:'Authoritative stored evidence for this project/content snapshot.',excerpt:'<script>untrusted transcript</script> Welcome to neuroscience.'}],
 recommendations:[],limitations:['Opening coverage is partial.']},prompt:{name:'comparison_answer',version:'2.1.0'},fallback_used:false,warnings:[]};
const chatCard=render(StructuredAnswerCard,{payload:structuredPayload});
assert(chatCard.includes('AI explanation')&&chatCard.includes('The inspected passage introduces the neuroscience series.'));
assert(chatCard.includes('Supporting evidence (1)')&&!/<details[^>]*\bopen\b/.test(chatCard));
assert(chatCard.indexOf('AI explanation')<chatCard.indexOf('Supporting evidence'));
assert(!chatCard.includes('Not enough evidence to name a winner')&&!chatCard.includes('probability of correctness'));
assert(!chatCard.includes('<script>')&&chatCard.includes('&lt;script&gt;'));
assert(chatCard.includes('0.09')&&chatCard.includes('4.85'));
const oldPayload=structuredClone(structuredPayload);delete oldPayload.answer.explanation;
assert(render(StructuredAnswerCard,{payload:oldPayload}).includes('What the evidence shows'));
const metricPayload={...structuredPayload,answer:{answer_type:'metric',summary:'Recorded public views.',metrics:[{slot:'content_1',name:'views',availability:'confirmed',value:0},{slot:'content_2',name:'views',availability:'unavailable',value:null}],evidence:[],limitations:[]}};
const metricCard=render(StructuredAnswerCard,{payload:metricPayload});assert(metricCard.includes('>0<')&&metricCard.includes('Unavailable'));
console.log('Chat answer contracts passed: explanation first, collapsed sources and caveats, escaped excerpts, actual timestamp ranges, honest observations, legacy compatibility and missing-versus-zero metrics.');

// Observability uses stored counters and timings without inventing cost or live health.
const {observabilityFixture}=await import('./observability-fixture.mjs');
const telemetry=observabilityFixture();
const {OperationCoverage,RunInspection,UsagePanel,SummaryCards,ReliabilityPanels}=load(path.join(sourceRoot,'components/CostDashboard.tsx'));
const health=render(ReliabilityPanels,{metrics:telemetry});
assert(health.includes('Response outcomes')&&health.includes('Validated response')&&health.includes('Operation reliability'));
assert(health.includes('2 classified / 2 operations')&&health.includes('0.0% failed'));
const historicalHealth=render(ReliabilityPanels,{metrics:{...telemetry,analytics:{}}});
assert(historicalHealth.includes('Outcomes not recorded.')&&!historicalHealth.includes('0.0% failed'));
const latencyCoverage=render(OperationCoverage,{metrics:telemetry});
assert(latencyCoverage.includes('Pricing coverage')&&latencyCoverage.includes('Latency by stage'));
assert(latencyCoverage.includes('9.32 s')&&!latencyCoverage.includes('Semantic analysis'));
assert(latencyCoverage.includes('100%')&&latencyCoverage.includes('Samples'));
const pricingCases=[
  {model_invocations:22,complete_model_calls:3,partial_model_calls:15,unpriced_model_calls:4,verified_pricing_coverage:3/22,primary:'14%',secondary:'82%'},
  {model_invocations:14,complete_model_calls:0,partial_model_calls:14,unpriced_model_calls:0,verified_pricing_coverage:0,primary:'0%',secondary:'100%'},
  {model_invocations:0,complete_model_calls:0,partial_model_calls:0,unpriced_model_calls:0,verified_pricing_coverage:null,primary:'—',secondary:'Not measured'},
];
for(const {primary,secondary,...counts} of pricingCases){
  const coverage=render(OperationCoverage,{metrics:{...telemetry,totals:{...telemetry.totals,...counts}}});
  assert(coverage.includes(`<strong>${primary}</strong>`));
  assert(coverage.includes(`<span>Complete or partial estimate</span><strong>${secondary}</strong>`));
}
assert(!latencyCoverage.includes('4 samples / mean')&&!latencyCoverage.includes('Operation mix and daily reported activity'));
const usageChart=render(UsagePanel,{metrics:telemetry});assert(usageChart.includes('6,803')&&usageChart.includes('946')&&usageChart.includes('Operation mix')&&usageChart.includes('Recent activity'));
assert(!usageChart.includes('<pre'));
const inspected=render(RunInspection,{run:telemetry.runs[0]});
assert(inspected.includes('Cost breakdown')&&inspected.includes('Output + thinking')&&inspected.includes('synthetic-pricing-1'));
assert(!inspected.includes('Inference estimate:')&&!inspected.includes('actual provider invocations'));
assert(!/<details[^>]*\bopen\b/.test(inspected));
const incomplete=structuredClone(telemetry);incomplete.totals.estimated_cost_usd=null;incomplete.totals.priced_subtotal_usd='0';incomplete.totals.cost_status='unavailable';incomplete.totals.pricing_coverage=null;incomplete.totals.verified_pricing_coverage=null;
const unknownSummary=render(SummaryCards,{metrics:incomplete,averages:{retrieval:null,llm:null}});
assert(unknownSummary.includes('Unavailable')&&!unknownSummary.includes('$0.00'));
assert(render(OperationCoverage,{metrics:incomplete}).includes('Not measured'));
const partial=structuredClone(incomplete);partial.totals.cost_status='partial';partial.totals.priced_subtotal_usd='.0044059';
assert(render(SummaryCards,{metrics:partial,averages:{retrieval:450,llm:9320}}).includes('Partial inference estimate'));
const zeroRun=render(RunInspection,{run:telemetry.runs[1]});assert(zeroRun.includes('$0.00')&&zeroRun.includes('0 model calls'));
const hostile=structuredClone(telemetry.runs[0]);hostile.llm_model='<script>untrusted</script>';
assert(!render(RunInspection,{run:hostile}).includes('<script>'));
console.log('Observability UI contracts passed: stored coverage, independent timing samples, token/activity charts, preserved pricing provenance, unknown/partial/zero costs, closed audit details and escaped metadata.');

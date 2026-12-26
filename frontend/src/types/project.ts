export type ContentPlatform = "youtube" | "instagram" | "facebook";
export type ContentSlot = "content_1" | "content_2";

export type ProjectCreateRequest = {
  content_1_url: string;
  content_2_url: string;
};

export type ProjectCreateResponse = {
  project_id: string;
  status: string;
  message: string;
};

export type IngestionJobStatus =
  | "PENDING"
  | "EXTRACTING_METADATA"
  | "EXTRACTING_TRANSCRIPT"
  | "CHUNKING"
  | "EMBEDDING"
  | "INDEXING"
  | "READY"
  | "PARTIAL_READY"
  | "FAILED";

export type IngestionStartResponse = {
  project_id: string;
  job_id: string;
  status: IngestionJobStatus;
  status_url: string;
  message: string;
};

export type IngestionStatusResponse = {
  project_id: string;
  job_id: string;
  status: IngestionJobStatus;
  progress_percent: number;
  retry_count: number;
  error_code?: string | null;
  error_message?: string | null;
  terminal_reason?: TerminalReason | null;
  created_at: string;
  updated_at: string;
  started_at?: string | null;
  completed_at?: string | null;
};

export type TerminalReason = "ready" | "partial_ready" | "failed" | "expired" | "cancelled";
export type ExecutionState = "active" | "terminal" | "unverified";
export type CreditDisposition = "held" | "consumed" | "released";
export type WorkspaceVisibility = "active" | "archived" | "history";
export type AnalysisDisposition = {
  job_id: string | null;
  job_status: IngestionJobStatus | null;
  execution_state: ExecutionState;
  credit_disposition: CreditDisposition;
  reconciliation_required: boolean;
};
export type AnalysisLifecycle = AnalysisDisposition & {
  project_id: string;
  reservation_id: string;
  reservation_state: string;
  visibility: "active" | "archived";
  archived_at: string | null;
  error_code: string | null;
  terminal_reason: TerminalReason | null;
  cancel_eligible: boolean;
  archive_eligible: boolean;
  restore_eligible: boolean;
};
export type WorkspaceProject = ProjectRecord & {
  analysis?: AnalysisLifecycle | null;
  is_latest_attempt?: boolean | null;
};
export type CancellationResponse = AnalysisLifecycle & {
  cancellation_applied: boolean;
  financial_state_verified: boolean;
};
export type AnalysisVisibilityResponse = AnalysisLifecycle & { visibility_changed: boolean };

export type ExtractionStatus =
  | "pending"
  | "extracting"
  | "ready"
  | "partial"
  | "failed";

export type ContentItem = {
  id?: string | null;
  content_id?: string | null;
  slot: ContentSlot;
  platform: ContentPlatform;
  url: string;
  title?: string | null;
  creator?: string | null;
  creator_handle?: string | null;
  description?: string | null;
  caption?: string | null;
  views?: number | null;
  likes?: number | null;
  comments?: number | null;
  reactions?: number | null;
  shares?: number | null;
  follower_count?: number | null;
  subscriber_count?: number | null;
  hashtags?: string[];
  upload_date?: string | null;
  duration_seconds?: number | null;
  engagement_rate?: number | null;
  thumbnail_url?: string | null;
  media_url?: string | null;
  audio_url?: string | null;
  metric_source_note?: string | null;
  transcript_source_note?: string | null;
  missing_fields?: string[];
  available_fields?: string[];
  completeness_score?: number | null;
  transcript_available: boolean;
  transcript_segment_count: number;
  transcript_language?: string | null;
  detected_language?: string | null;
  language_confidence?: number | null;
  transcript_source?: string | null;
  extraction_status: ExtractionStatus;
  error_message?: string | null;
};

export type VideoMetadata = ContentItem;

export type TranscriptSegment = {
  segment_index: number;
  start_time?: number | null;
  end_time?: number | null;
  text: string;
};

export type TranscriptPreviewResponse = {
  project_id: string;
  slot?: ContentSlot | null;
  platform: ContentPlatform;
  transcript_available: boolean;
  transcript_segment_count: number;
  transcript_language?: string | null;
  detected_language?: string | null;
  language_confidence?: number | null;
  transcript_source?: string | null;
  transcript_source_note?: string | null;
  segments: TranscriptSegment[];
};

export type ContentChunkCount = {
  slot?: string | null;
  label: string;
  platform: ContentPlatform | string;
  chunks: number;
};

export type IndexProjectResponse = {
  project_id: string;
  status: "indexed" | "failed";
  embedding_model: string;
  qdrant_collection: string;
  total_chunks: number;
  youtube_chunks: number;
  instagram_chunks: number;
  facebook_chunks?: number;
  chunks_by_platform?: Record<string, number>;
  chunks_by_slot?: Record<string, number>;
  chunks_by_source_type?: Record<string, number>;
  content_chunk_counts?: ContentChunkCount[];
  message?: string | null;
};

export type RetrieveProjectChunksRequest = {
  purpose?: "assistant" | "evidence_search";
  query: string;
  top_k?: number;
  platform?: ContentPlatform | null;
  slot?: ContentSlot | null;
  source_type?: "metadata" | "description" | "hook" | "transcript" | null;
};

export type RetrievalMatchDetails = {
  rank: number;
  vector_match: boolean;
  semantic_similarity: number;
  keyword_overlap: number;
  matching_terms: string[];
  contributions: Record<string, number>;
};

export type RetrievalDiagnostics = {
  policy_version: string;
  embedding_model: string;
  embedding_version: string | null;
  vector_index_status: VectorIndexStatus;
  strategy: string;
  vector_matches: number;
  eligible_candidates: number;
  returned_by_slot: Record<string, number>;
  weights: Record<string, number>;
};

export type RetrievedChunk = {
  match_details?: RetrievalMatchDetails | null;
  chunk_id?: string | null;
  evidence_revision?: string | null;
  content_id?: string | null;
  slot?: string | null;
  platform: string;
  source_type: string;
  score: number;
  chunk_index?: number | null;
  start_time?: number | null;
  end_time?: number | null;
  title?: string | null;
  creator?: string | null;
  citation_label: string;
  text: string;
};

export type StoredEvidenceChunk = Omit<RetrievedChunk, "score"> & {
  chunk_id: string;
  project_id: string;
  evidence_revision?: string | null;
};

export type VectorIndexStatus = "ready" | "pending" | "reindex_required" | "unavailable";

export type EvidenceChunkListResponse = {
  vector_index_status: VectorIndexStatus;
  project_id: string;
  total_chunks: number;
  chunks: StoredEvidenceChunk[];
};

export type RetrieveResponse = {
  purpose?: "assistant" | "evidence_search";
  diagnostics?: RetrievalDiagnostics | null;
  retrieval_mode?: string;
  retrieval_run_id?: string | null;
  retrieval_latency_ms?: number | null;
  evidence_limitations?: string[];
  project_id: string;
  query: string;
  applied_platform?: ContentPlatform | null;
  applied_slot?: ContentSlot | null;
  applied_source_type?: "metadata" | "description" | "hook" | "transcript" | null;
  total_results: number;
  results: RetrievedChunk[];
};

export type ChatCitation = {
  platform: string;
  source_type: string;
  citation_label: string;
  text: string;
  score?: number | null;
};

export type ChatTrace = {
  mode:
    | "direct_metric_answer"
    | "gemini_rag_answer"
    | "gemini_structured_answer"
    | string;
  model: string;
  intent?: string | null;
  retrieved_sources?: number | null;
  has_creator_insights?: boolean | null;
  has_structured_metadata?: boolean | null;
  has_memory?: boolean | null;
  prompt_context_summary?: {
    structured_context_chars?: number;
    retrieved_context_chars?: number;
    insight_context_chars?: number;
    history_message_count?: number;
    citation_count?: number;
  } | null;
  structured_answer_type?: StructuredAnswerType | null;
  prompt_name?: string | null;
  prompt_version?: string | null;
  fallback_used?: boolean | null;
};

export type StructuredAnswerType = "metric" | "comparison" | "recommendation";

export type StructuredEvidenceItem = {
  evidence_id?: string | null;
  start_time?: number | null;
  end_time?: number | null;
  citation_label: string;
  claim: string;
  slot?: ContentSlot | null;
  platform?: string | null;
  source_type?: string | null;
  excerpt?: string | null;
};

export type StructuredMetricItem = {
  name: string;
  slot: ContentSlot;
  value?: string | number | null;
  availability: "confirmed" | "unavailable";
  citation_label?: string | null;
};

export type StructuredRecommendationItem = {
  recommendation_id?: string | null;
  target_content_id?: string | null;
  target_slot?: ContentSlot | null;
  experiment?: string | null;
  limitation?: string | null;
  recommendation: string;
  rationale: string;
  priority: "high" | "medium" | "low";
  citation_labels: string[];
};

export type MetricStructuredAnswer = {
  explanation?: StructuredExplanationPoint[];
  objective?: ComparisonObjective | null;
  evidence_status?: string;
  answer_type: "metric";
  summary: string;
  metrics: StructuredMetricItem[];
  evidence: StructuredEvidenceItem[];
  limitations: string[];
};

export type ComparisonStructuredAnswer = {
  explanation?: StructuredExplanationPoint[];
  decision_status?: string | null;
  objective?: ComparisonObjective | null;
  evidence_status?: string;
  answer_type: "comparison";
  winner: "content_1" | "content_2" | "tie" | "insufficient_evidence";
  confidence: number;
  key_reasons: string[];
  evidence: StructuredEvidenceItem[];
  limitations: string[];
  recommendations: StructuredRecommendationItem[];
};

export type RecommendationStructuredAnswer = {
  explanation?: StructuredExplanationPoint[];
  hypothetical_draft?: { target_content_id: string; recommendation_id: string; text: string; status: "hypothesis" } | null;
  objective?: ComparisonObjective | null;
  evidence_status?: string;
  answer_type: "recommendation";
  summary: string;
  recommendations: StructuredRecommendationItem[];
  evidence: StructuredEvidenceItem[];
  limitations: string[];
};

export type StructuredExplanationPoint = {
  text: string;
  citation_labels: string[];
};

export type StructuredAnswer =
  | MetricStructuredAnswer
  | ComparisonStructuredAnswer
  | RecommendationStructuredAnswer;

export type StructuredAnswerPayload = {
  answer: StructuredAnswer;
  prompt: {
    name: string;
    version: string;
  };
  fallback_used: boolean;
  warnings: string[];
};

export type ChatMessage = {
  role: "user" | "assistant";
  content: string;
  citations?: ChatCitation[];
  trace?: ChatTrace | null;
  structuredAnswer?: StructuredAnswerPayload | null;
};

export type StoredChatMessage = {
  message_id: string;
  session_id: string;
  project_id: string;
  role: "user" | "assistant" | "system";
  content: string;
  created_at: string;
  citations?: ChatCitation[] | null;
};

export type ChatHistoryResponse = {
  project_id: string;
  session_id: string;
  messages: StoredChatMessage[];
};

export type ComparisonObjective = "balanced" | "reach" | "engagement" | "creative_quality";

export type ChatStreamRequest = {
  objective?: ComparisonObjective | null;
  message: string;
  session_id?: string | null;
  submission_id: string;
};

export type MetricSourceMethod =
  | "public_extractor"
  | "user_verified"
  | "manual_entry"
  | "screenshot_verified"
  | "meta_api"
  | "unavailable";

export type MetricSourcePlatform =
  | "youtube"
  | "instagram"
  | "facebook"
  | "meta";

export type MetricScope =
  | "native"
  | "cross_post"
  | "combined"
  | "verified_override";

export type MetricSourceRecord = {
  id: string;
  project_id: string;
  platform: string;
  source_platform: string;
  source_method: string;
  metric_scope: string;
  url?: string | null;
  views?: number | null;
  likes?: number | null;
  reactions?: number | null;
  comments?: number | null;
  shares?: number | null;
  followers?: number | null;
  engagement_rate?: number | null;
  confidence: string;
  note?: string | null;
  created_at: string;
  updated_at: string;
};

export type MetricCompletenessItem = {
  label: string;
  status: string;
  available_fields: string[];
  missing_fields: string[];
  note?: string | null;
};

export type MetricSummaryResponse = {
  project_id: string;
  metric_completeness_score: number;
  instagram_native_status: string;
  facebook_crosspost_status: string;
  combined_meta_status: string;
  youtube_status: string;
  combined_meta_engagement_rate?: number | null;
  combined_meta_interactions?: number | null;
  combined_meta_views?: number | null;
  records: MetricSourceRecord[];
  completeness: MetricCompletenessItem[];
  notes: string[];
};

export type VerifiedMetricInput = {
  platform: MetricSourcePlatform;
  source_platform: MetricSourcePlatform;
  metric_scope: MetricScope;
  source_method?: MetricSourceMethod;
  url?: string | null;
  views?: number | null;
  likes?: number | null;
  reactions?: number | null;
  comments?: number | null;
  shares?: number | null;
  followers?: number | null;
  note?: string | null;
};

export type SaveVerifiedMetricsResponse = {
  status: string;
  record: MetricSourceRecord;
  summary: MetricSummaryResponse;
};

export type MetadataAvailabilityItem = {
  slot: ContentSlot;
  platform: ContentPlatform;
  url: string;
  available_fields: string[];
  missing_fields: string[];
  completeness_score: number;
  note: string;
};

export type MetadataAvailabilityResponse = {
  project_id: string;
  items: MetadataAvailabilityItem[];
};

export type HookAnalysis = {
  hook_text?: string | null;
  hook_type: string;
  hook_score: number;
  clarity_reason: string;
  detected_patterns: string[];
};

export type InsightScores = {
  policy_version?: string;
  hook_clarity: number;
  problem_solution_clarity: number;
  cta_strength: number;
  caption_strength: number;
  audience_specificity: number;
  creative_structure_score: number;
  public_performance_score: number;
  creator_efficiency_score: number;
  metadata_completeness: number;
  engagement_confidence: number;
  overall_score: number;
};

export type EvidenceScoreBreakdown = {
  score: number | null;
  status: string;
  coverage: number;
  rationale: string;
  missing_inputs: string[];
  limitations?: string[];
  components?: { feature: string; rule: string; source: string; score: number | null; contribution: number | null }[];
};

export type CreatorScoring = {
  metrics?: { counts: Record<string, number | null>; rates_percent: Record<string, number | null>; engagement_status: string; views_per_current_creator_size: number | null; publication_date: string | null; observed_at: string | null; limitations: string[] };
  evidence?: { metric_completeness: number; transcript_status: string; source_reliability: string; limitations: string[] };
  policy: { version: string };
  reach: EvidenceScoreBreakdown;
  engagement: EvidenceScoreBreakdown;
  public_performance: EvidenceScoreBreakdown;
  creator_efficiency: EvidenceScoreBreakdown;
  creative_structure: EvidenceScoreBreakdown;
  overall: EvidenceScoreBreakdown;
};

export type ContentInsight = {
  semantic_analysis?: SemanticAnalysis;
  semantic_scoring?: CreatorScoring | null;
  content_id?: string | null;
  scoring?: CreatorScoring | null;
  slot: string;
  label: string;
  platform: string;
  title?: string | null;
  creator?: string | null;
  hook_analysis: HookAnalysis;
  scores: InsightScores;
  strengths: string[];
  weaknesses: string[];
  missing_metadata: string[];
  available_metadata: string[];
  metric_confidence_note: string;
  top_improvement?: string | null;
};

export type ComparisonInsight = {
  confirmed_metric_winner?: string | null;
  creator_efficiency_winner?: string | null;
  creative_structure_winner?: string | null;
  hook_winner?: string | null;
  overall_insight_winner?: string | null;
  main_reason: string;
  confidence_note: string;
  top_recommendations: string[];
  example_rewrite_for_content_2?: string | null;
};

export type CreatorInsightSummaryResponse = {
  intelligence?: ObservedIntelligence | null;
  goal_comparison?: GoalComparison | null;
  creator_recommendations?: CreatorRecommendationBundle | null;
  project_id: string;
  content_1?: ContentInsight | null;
  content_2?: ContentInsight | null;
  comparison: ComparisonInsight;
  notes: string[];
};

export type ProjectRecord = {
  project_id: string;
  content_1_url: string;
  content_2_url: string;
  content_1_platform: ContentPlatform;
  content_2_platform: ContentPlatform;
  youtube_url?: string | null;
  instagram_url?: string | null;
  status: string;
  created_at: string;
  updated_at: string;
};

export type ProjectDetailResponse = ProjectRecord & {
  content_items: ContentItem[];
  youtube?: ContentItem | null;
  instagram?: ContentItem | null;
};

export type HealthResponse = {
  status: string;
  service?: string;
  environment?: string;
  message?: string;
};

export type LlmHealthResponse = {
  status: string;
  provider: string;
  model: string;
  configured: boolean;
  message?: string | null;
};

export type LlmGenerationTestResponse = {
  status: string;
  provider: string;
  model: string;
  generated_text?: string | null;
  message?: string | null;
};

export type RecommendationEvidence = {
  evidence_id: string;
  project_id: string;
  content_id: string;
  slot: "content_1" | "content_2";
  platform: string;
  role: "target" | "comparison_context";
  source_type: "opening" | "transcript" | "description" | "metric_snapshot";
  excerpt: string | null;
  start_time: number | null;
  end_time: number | null;
  metric_values: Record<string, number | null>;
  metric_provenance: Record<string, unknown>;
  input_revision: string;
  transcript_revision: string | null;
  semantic_snapshot_id: string | null;
};

export type GroundedCreatorRecommendation = {
  id: string;
  project_id: string;
  target_content_id: string;
  target_slot: "content_1" | "content_2";
  target_platform: string;
  selected_objective: string;
  category: string;
  detected_weakness: string;
  signals?: { feature: string; classification: string }[];
  observed_signal: string;
  evidence_status: string;
  evidence: RecommendationEvidence[];
  title: string;
  recommended_change: string;
  rationale: string;
  experiment: string;
  hypothesis: string;
  limitation: string;
  basis: string;
  priority: { label: "high" | "medium" | "low"; score: number; explanation: string };
  comparison: { selected_objective_status: string; dimension: string | null; dimension_status: string | null };
  example: { target_content_id: string; method: "deterministic_template"; text: string; limitation: string; source_evidence_ids: string[] } | null;
};

export type CreatorRecommendationBundle = {
  policy_version: string;
  project_id: string;
  selected_objective: string;
  status: "ready" | "no_supported_actions" | "unavailable";
  recommendations: GroundedCreatorRecommendation[];
  findings: {
    id: string;
    target_content_id: string | null;
    target_slot: string | null;
    category: string;
    status: string;
    observation: string;
    missing_evidence: string[];
    limitations: string[];
    evidence: RecommendationEvidence[];
  }[];
  limitations: string[];
};


export type DecisionOutcome = "content_1" | "content_2" | "tie" | "insufficient_evidence" | "incomparable";
export type DimensionLeader = {
  dimension: string; metric: string; interpretation: "descriptive" | "heuristic";
  outcome: DecisionOutcome; winner_slot: ContentSlot | null; winner_content_id: string | null;
  eligibility: { status: string; reasons: string[]; missing_evidence: string[] };
  values: Record<string, number | null>; units: string; explanation: string; limitations: string[];
  difference_content_1_minus_content_2: number | null;
};
export type GoalComparison = {
  project_id: string; selected_objective: ComparisonObjective; outcome: DecisionOutcome;
  winner_slot: ContentSlot | null; winner_content_id: string | null;
  decision_policy_version: string; metric_policy_version: string; creative_policy_version: string | null;
  explanation: string; limitations: string[]; missing_evidence: string[];
  raw_objective_values: Record<string, number | null>; objective_units: string;
  eligibility: DimensionLeader["eligibility"];
  dimension_leaders: Record<string, DimensionLeader>;
  objective_decisions: Record<ComparisonObjective, DimensionLeader>;
};
export type SemanticAnalysis = {
  status: "pending" | "ready" | "unavailable" | "failed";
  snapshot_id?: string | null; input_revision?: string; model_id?: string;
  reason?: string; error_code?: string | null; cache_hit?: boolean;
  limitations?: string[]; attempts?: number;
  assessments?: { feature: string; value: string; status: string; explanation: string }[];
};
export type ProviderStatus = { provider_emergency_stop: boolean; provider_calls_enabled: boolean; extraction_available: boolean };

export type ObservedEvidence = {evidence_id:string; project_id:string; content_id:string; slot:ContentSlot; platform:string; source_type:string; text:string; evidence_revision:string; start_time:number|null; end_time:number|null};
export type HookMessageScope = {
  kind: "timed" | "word_passage" | "description" | "unavailable";
  label: string;
  coverage: "complete" | "partial" | "word_limited" | "unavailable";
  requested_end: number | null;
  actual_ranges: [number, number][];
  word_count: number;
};
export type StructureObservation = {
  id:string;rule_id:string;policy_version:string;matched:boolean;observation:string;
  measured:Record<string,unknown>;evidence_ids:string[];evidence_quality:string;limitation:string;
};
export type HookMessageAssessment = Omit<StructureObservation,"matched"> & {
  matched: boolean | null;
  status: "detected" | "not_detected" | "not_assessable";
  title: string;
  scope: HookMessageScope;
  excerpt: string | null;
  excerpt_start: number | null;
  excerpt_end: number | null;
  action_eligible: boolean;
};
export type HookMessageAnalysis = {
  policy_version: string;
  status: "assessed" | "partial" | "not_assessable";
  topic_candidates: string[];
  opening_scope: HookMessageScope;
  assessments: HookMessageAssessment[];
  limitations: string[];
};
export type ObservedContent = {content_id:string;slot:ContentSlot;title:string|null;creator:string|null;platform:string;input_revision:string;observed_at:string|null;publication_date:string|null;values:Record<string,number|null>;scores:Record<string,number|null>;observations:StructureObservation[];hook_message?:HookMessageAnalysis;evidence:ObservedEvidence[];limitations:string[]};
export type ObservedDecision = {comparison_scope?:"same_platform"|"cross_platform_descriptive";dimension:string;policy_version:string;status:string;outcome:string;winner_slot:ContentSlot|null;winner_content_id:string|null;values:Record<string,number|null>;difference:number|null;units:string;explanation:string;missing_inputs:string[];limitations:string[]};
export type ObservedRecommendation = {id:string;policy_version:string;target_content_id:string;target_slot:ContentSlot;category:string;title:string;observation:string;trigger_rule:string;evidence_ids:string[];action:string;experiment:string;rationale:string;limitation:string;priority:{label:string;score:number;evidence_support:number;objective_relevance:number;actionability:number}};
export type ObservedIntelligence = {policy_version:string;text_policy_version:string;project_id:string;snapshot_revision:string;contents:ObservedContent[];decisions:Record<string,ObservedDecision>;recommendations:ObservedRecommendation[];limitations:string[]};

import type { EvaluationTrialSummary, RepetitionSummary, JudgeReview, JudgeReviewInput, RunJudgeCalibration, RunJudgeReviews } from "@es-agentflow/sdk";
import type { EvaluationRunInput } from "../responses/resources/evals.ts";
import type { ConversationDiagnostics } from "../responses/conversations.ts";
import type { EvaluationRun } from "../responses/evaluations.ts";
import type { ChatArtifact, ChatEntry, ChatSnapshot } from "../live-chat.ts";

export const judgeAgentId = "e1a1f5f0-7f30-4d2b-8fc6-2b8c8e0d1b2a";
export const evalImproverId = "7c07bebd-a1d8-4b35-8a93-f6a930e854df";
export const reviewNextStep = "After completing the work, briefly explain the decision and any limitations. The app supplies the comparison table. Leave all results, numbers, costs and run IDs to the app.";
export const evaluationsPath = "/lab/evals";
export const runStatuses = ["queued", "running", "completed", "failed", "cancelled"] as const;
export type RunStatus = typeof runStatuses[number];
export type Reasoning = { mode: string; effort?: string | null; reasoning_budget_tokens?: number | null };
export interface ModelConfig { model_id: string; reasoning: Reasoning }
export interface Viewer { userId: string; admin: boolean }
export interface Turn {
  reviewer_type?: "human" | "ai" | "programmatic";
  review_split?: "development" | "holdout";
  reviewed_turn_count?: number;
  question: string;
  expected_answer: string;
  turn_id?: string | null;
  required_tool_calls?: string[];
  forbidden_tool_calls?: string[];
}
export interface ToolMock { tool_id: string; tool_name: string; contract_hash: string; response: unknown }
export interface MockTool { tool_id: string; tool_name: string; label: string; assigned_to_agent?: boolean }
export interface MockTemplate extends ToolMock { is_mcp: boolean; output_schema: object | null }
export interface CaseInput { tool_effects_mode?: "isolated" | "live" | null; id?: string | null; scenario_id: string | null; eval_environment: string | null; turns: Turn[]; tool_mocks?: ToolMock[] }
export interface SetInput { name: string; eval_environment: string | null; questions: CaseInput[] }
export interface QuestionSet extends SetInput {
  holdout_set_id?: string | null;
  id: string;
  source: "user" | "packaged";
  owner_user_id: string | null;
  owner_principal?: { principal_id: string; display_name: string | null } | null;
  created_at?: string | null;
  updated_at?: string | null;
  mocked_tools?: string[];
  live_tools?: string[] | null;
  excluded_scenario_count?: number;
  incomplete_questions?: CaseInput[];
}
export { EvaluationQuestionSetError } from '../../../integration/dist/conversation.js';
export interface Environment {
  name: string;
  mocked_tools: string[];
  live_tools: string[] | null;
  reference_datetime?: string | null;
  reference_timezone?: string | null;
}
export interface EvaluationDraft {
  agentId: string;
  model?: ModelConfig;
  overrides?: {
    prompt_blocks?: { unsaved?: { name: string; body: string; message: "system" }[]; remove?: string[] };
    runtime_overrides?: Record<string, number | null>;
  };
}
export interface RunInput extends Pick<EvaluationRunInput, "name"> {
  trials_per_question?: number;
  acknowledged_tool_effects?: string[];
  source_question_ids?: string[];
  source_reuse?: "questions_and_judge" | "replay";
  agent_id: string;
  question_set_ids: string[];
  candidates: (ModelConfig & { source_candidate_position?: number; label?: string; overrides?: EvaluationDraft["overrides"] })[];
  judge?: ModelConfig;
  max_cost_usd: string | null;
  source_run_id?: string;
  use_current_question_sets?: boolean;
}
export interface Metric { value: number | null; unit: string; status: string; reason?: string | null; covered_attempts?: number; total_attempts?: number }
export interface Measures {
  cost: Metric;
  execution_time: Metric;
  approval_wait?: Metric;
  tokens?: {
    total: number | null; input?: number | null; output?: number | null; cached?: number | null; reasoning?: number | null;
    status?: string; reason?: string | null;
  };
  llm_calls?: number;
  skill_loads?: number;
  tool_calls?: number;
  held_usd?: string | null;
  started_at?: string | null;
  completed_at?: string | null;
  waiting_for_user?: boolean;
}
export interface Judge extends ModelConfig {
  human_review_available?: boolean;
  judge_contract?: { sha256: string } | null;
  id: string;
  attempt_number: number;
  conversation_id: string | null;
  status: string;
  verdict: { method?: "model" | "tool_requirements" | "verdict_match"; verdict: "pass" | "fail"; reason: string } | null;
  turn_verdicts?: { verdict: string; reason: string }[] | null;
  error?: string | null;
  error_category?: string | null;
  metrics?: Measures;
}
export interface Attempt {
  overrides?: Record<string, unknown> & { skills?: { unsaved?: unknown[]; add?: string[] } | null } | null;
  id: string;
  question_id: string;
  agent_id: string;
  model_id: string | null;
  reasoning: Reasoning;
  candidate_position: number;
  attempt_number: number;
  conversation_id: string | null;
  candidate_answer: string | null;
  label?: string | null;
  status: string;
  error?: string | null;
  error_category?: string | null;
  failed_turn?: number | null;
  judge_attempts: Judge[];
  metrics?: Measures;
}
export interface RunQuestion extends CaseInput { question_position?: number; trial_number?: number; id: string; position: number; candidate_attempts: Attempt[] }
export interface RunProvenance {
  baseline_candidate_position?: number | null;
  session_id: string;
  run_id: string;
  attempt_id?: string | null;
  stage?: string | null;
  scope?: "attempt" | "question_set";
  validation_question_set_ids?: string[] | null;
}
export interface Run extends Pick<EvaluationRun, "name"> {
  is_holdout?: boolean;
  holdout_set_ids?: string[];
  is_skill_preview?: boolean;
  trials_per_question?: number;
  trial_summary?: EvaluationTrialSummary | null;
  repetition_summary?: RepetitionSummary | null;
  id: string;
  owner_user_id: string;
  status: RunStatus;
  created_at: string;
  updated_at: string;
  question_set_ids: string[];
  max_cost_usd: string | null;
  judge: ModelConfig;
  source_evaluation?: RunProvenance | null;
  agent_configuration?: { source_run_id?: string | null; baseline_run_id?: string | null; purpose?: string; name?: string } | null;
  activity?: { kind: string; enqueued: number; done: number } | null;
  questions: RunQuestion[];
  answers_omitted?: boolean;
}
export type Verdict = { verdict: "pass" | "fail"; reason: string };
export interface JudgeAnswer {
  id: string;
  attempt_number: number;
  status: string;
  verdict: Verdict | null;
  turn_verdicts: { verdict: string; reason: string; turn?: number }[] | null;
  error: string | null;
}
export interface AttemptAnswer {
  id: string;
  candidate_position: number;
  attempt_number: number;
  status: string;
  candidate_answer: string | null;
  error: string | null;
  failed_turn: number | null;
  judge_attempts: JudgeAnswer[];
}
export interface QuestionAnswers {
  run_id: string;
  question_id: string;
  attempts: AttemptAnswer[];
  stale?: boolean;
}
export interface RunSummary extends Omit<Run, "questions"> {
  first_question: string | null;
  question_count: number;
  candidate_attempt_count: number;
  completed_candidate_attempt_count: number;
  total_cost: Metric;
  total_execution_time: Metric;
}
export interface CandidateReport {
  matched?: { scored: number; passed: number; excluded: number; false_passes: number | null; false_failures: number | null };
  verdict_comparison?: {
    false_passes: number; false_failures: number; paired: number;
    improved: number; regressed: number; repeated: number; inconsistent: number;
  };
  candidate_position: number;
  model_id: string | null;
  planned_attempts?: number;
  scored_attempts?: number;
  planned_task_success: Metric;
  conditional_accuracy: Metric;
  scoring_coverage: Metric;
  cost: Metric;
  latency: Metric;
  tokens: Metric;
}
export interface Report {
  run_id: string;
  status: RunStatus;
  questions: { question_id: string; total_cost?: Metric; total_execution_time?: Metric }[];
  candidates: CandidateReport[];
  scoring_judges?: ModelConfig[];
  total_cost: Metric;
  total_execution_time: Metric;
  run_budget?: { status: string; limit: Budget | null; unavailable_reason?: string | null } | null;
}
interface Budget { cap_usd: string; settled_usd: string; held_usd: string; remaining_usd: string }
export interface MonthlyBudget {
  budget_status: "available" | "unavailable";
  budget_unavailable_reason: string | null;
  shared_budget?: Budget | null;
  user_budget?: Budget | null;
}
interface Admission extends MonthlyBudget {
  judge: ModelConfig;
  max_cost_usd: string | null;
}
export interface Preflight extends Admission { tool_effects_to_acknowledge?: string[]; candidate_slots: number; judge_slots: number }
export interface BulkPreflight extends Admission { count: number; projected_cost_usd: string | null }
export type BulkKind = "rerun-failed" | "rejudge";
export type BulkInput = { errors_only?: boolean; include_unknown?: boolean; only_verdict?: "fail"; judge?: ModelConfig };
export interface CatalogPage<T> { rows: T[]; next: string | null }
export interface SetupOptions {
  agents: { id: string; name: string; model?: string | null; reasoning?: Reasoning | null }[];
  models: { id: string; name: string; provider?: string; reasoning: string[]; defaultEffort?: string | null; judge: boolean; tools?: boolean }[];
}
export interface EvaluationTranscript {
  id: string;
  title: string;
  entries: ChatEntry[];
  infoAccess?: ChatSnapshot["infoAccess"];
}
export type RetryKind = "candidate-attempts" | "judge-attempts" | "questions";

export type AiLabels = Record<string, "pass" | "fail">;
export interface ReviewApi {
  prepare?(run: string, split: "development" | "holdout", signal: AbortSignal, labels?: AiLabels): Promise<QuestionSet>;
  reserve?(run: string, signal: AbortSignal): Promise<QuestionSet>;
  list(run: string, signal: AbortSignal): Promise<RunJudgeReviews>;
  save(run: string, judge: string, input: JudgeReviewInput, signal: AbortSignal): Promise<JudgeReview>;
  calibration(run: string, signal: AbortSignal): Promise<RunJudgeCalibration>;
}

export interface EvaluationsRepository {
  reviewConversation?(id: string): string | null;
  startImprovement?(run: Run, signal: AbortSignal, judgeSetId?: string): Promise<string>;
  readonly reviews?: ReviewApi;
  readonly key: string;
  viewer(signal: AbortSignal): Promise<Viewer>;
  runs(cursor: string | null, signal: AbortSignal): Promise<CatalogPage<RunSummary>>;
  run(id: string, signal: AbortSignal): Promise<Run>;
  report(run: Run, signal: AbortSignal): Promise<Report>;
  answers(run: Run, questionId: string, signal: AbortSignal): Promise<QuestionAnswers>;
  sets(cursor: string | null, signal: AbortSignal): Promise<CatalogPage<QuestionSet>>;
  questionSet(id: string, signal: AbortSignal): Promise<QuestionSet>;
  environments(signal: AbortSignal): Promise<Environment[]>;
  mockTools(agentId: string | undefined, signal: AbortSignal): Promise<MockTool[]>;
  mockTemplate(toolId: string, signal: AbortSignal): Promise<MockTemplate>;
  saveQuestion(baseline: QuestionSet, itemId: string, question: CaseInput, signal: AbortSignal): Promise<QuestionSet>;
  saveSet(id: string | null, input: SetInput, signal: AbortSignal, options?: {
    baseline?: QuestionSet;
    idempotencyKey?: string;
  }): Promise<QuestionSet>;
  deleteSet(id: string, signal: AbortSignal): Promise<void>;
  agentName(agentId: string, signal: AbortSignal): Promise<string | null>;
  setup(signal: AbortSignal): Promise<SetupOptions>;
  monthlyBudget(signal: AbortSignal): Promise<MonthlyBudget>;
  preflight(input: RunInput, signal: AbortSignal): Promise<Preflight>;
  launch(input: RunInput, key: string, signal: AbortSignal): Promise<Run>;
  cancel(id: string, signal: AbortSignal): Promise<Run>;
  rerun(run: Run, kind: RetryKind, id: string, key: string, signal: AbortSignal): Promise<Run>;
  bulkPreflight(run: Run, kind: BulkKind, input: BulkInput, signal: AbortSignal): Promise<BulkPreflight>;
  bulk(run: Run, kind: BulkKind, input: BulkInput, key: string, signal: AbortSignal): Promise<Run>;
  conversation(run: Run, id: string, signal: AbortSignal): Promise<EvaluationTranscript>;
  conversationInfo?(run: Run, id: string, signal: AbortSignal): Promise<ConversationDiagnostics | null>;
  artifact(run: Run, conversationId: string, artifactId: string, signal: AbortSignal): Promise<ChatArtifact>;
  improve(run: Run, attemptId: string, signal: AbortSignal): Promise<string>;
  adopt(run: Run, position: number, name: string, signal: AbortSignal): Promise<string>;
  validate(run: Run, position: number, input: { question_set_ids: string[]; max_cost_usd: string }, key: string, signal: AbortSignal): Promise<Run>;
  retire(): void;
}
export type QuestionSetRepository = Pick<EvaluationsRepository, "questionSet" | "mockTools" | "mockTemplate" | "saveQuestion" | "saveSet" | "deleteSet">;

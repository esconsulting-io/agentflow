import type { RecordIconFields } from './record-icons';
import { routedViews } from './routed-views.ts';
import type { AgentLabAutoState } from "./responses/evaluations.ts";
import type { AgentRuntimeOverrides } from "./responses/agents.ts";
import type { ConversationInfo } from "./responses/conversations.ts";
import type { ModelInfo } from "./responses/models.ts";
import type { AgentLabSeedRequest } from '@es-agentflow/sdk';
import type { ExperimentResponseTarget, ResponseFeedback, ExperimentTrace, ExperimentTraceDebug, ExperimentPromotedAgent, ExperimentPromotionDraft } from "./experiment-responses.ts";
import type { Experiment, Turn } from "./agent-lab.ts";
import type { ChatArtifact } from "./live-chat.ts";

export const experimentPath = routedViews.experiments.path;
export const experimentKinds = [
  { id: "agents", label: "Compare agents", description: "One baseline agent and up to two other agents." },
  { id: "configurations", label: "Compare configurations", description: "Compare two or three runs of the same agent with different settings." },
  { id: "consistency", label: "Test consistency", description: "Run the same agent two or three times against the same prompt." },
] as const;
export type ExperimentKind = typeof experimentKinds[number]["id"];
export const maxExperimentCandidates = 3;
export const maxExperimentTitle = 120;
export const maxExperimentPrompt = 20_000;
export const maxExperimentRecommendationFeedback = 4_000;

export interface ExperimentCandidate extends RecordIconFields {
  id: string;
  agentId: string;
  parentId: string | null;
  name: string;
  available: boolean;
  runtimeDefaults?: AgentRuntimeOverrides | null;
  overrides?: AgentRuntimeOverrides | null;
}
export interface ExperimentCandidateDetails {
  description: string;
  runtime: AgentRuntimeOverrides | null;
  instructions: string | null;
  resources: Partial<Record<ExperimentResourceKind, ExperimentResource[]>>;
}

export const experimentResourceKinds = [
  { id: "tools", label: "Tools" },
  { id: "knowledge", label: "Knowledge bases" },
  { id: "skills", label: "Skills" },
  { id: "artifacts", label: "Artifacts" },
  { id: "guardrails", label: "Guardrails" },
] as const;
export type ExperimentResourceKind = typeof experimentResourceKinds[number]["id"];
export interface ExperimentResource {
  id: string;
  name: string;
  description?: string;
}
export interface ExperimentEvaluation {
  run: string;
  attempt?: string;
  candidateIds?: string[];
}
export interface ExperimentSession extends Experiment {
  slots: ExperimentCandidate[];
  readOnly: boolean;
  access: "owner" | "editor" | "viewer" | "unknown";
  canChangeSlots: boolean;
  sourceSeed?: AgentLabSeedRequest;
  evaluation?: ExperimentEvaluation;
  evaluationRuns?: ExperimentEvaluation[];
  validationCandidateIds?: string[];
  canPrepareEvaluation?: boolean;
  auto?: AgentLabAutoState;
  moreTurns?: boolean;
}
export type ExperimentFollowUp =
  | { mode: "manual" }
  | { mode: "assisted"; goal: string; context: string };

export const experimentImprovementQuestion = "What would you like to be different about this response?";

export function experimentRecommendationFeedback(goal: string, context = "") {
  return [goal.trim(), context.trim()].filter(Boolean).join("\n\n");
}
export interface ExperimentValidationDraft {
  candidateIds: string[];
  scope: "attempt" | "question_set";
  maximumCost: string;
}
export interface ExperimentSetupRun {
  candidate: ExperimentCandidate;
  overrides?: AgentRuntimeOverrides | null;
}
export interface ExperimentSetup {
  title: string;
  candidateIds: string[];
  kind: ExperimentKind;
  seed?: AgentLabSeedRequest;
}
export type ExperimentSlotChange =
  | { action: "add"; candidateId: string }
  | { action: "replace"; slotId: string; candidateId: string }
  | { action: "remove"; slotId: string }
  | { action: "configure"; slotId: string; overrides: AgentRuntimeOverrides | null };
export type ExperimentRecommendationChange =
  | { action: "generate"; feedback: string }
  | { action: "approve" | "reject"; proposalId: string };

export interface ExperimentsRepository {
  mode: "demo" | "live";
  executionUnavailable: string | null;
  listExperiments(signal: AbortSignal): Promise<Experiment[]>;
  getExperiment(id: string, signal: AbortSignal): Promise<ExperimentSession>;
  getCandidateDetails?(id: string, slotId: string, signal: AbortSignal): Promise<ExperimentCandidateDetails>;
  listModels?(signal: AbortSignal): Promise<ModelInfo[]>;
  listCandidates(signal: AbortSignal): Promise<ExperimentCandidate[]>;
  createExperiment(setup: ExperimentSetup, signal: AbortSignal): Promise<ExperimentSession>;
  updateSlot(id: string, change: ExperimentSlotChange, signal: AbortSignal): Promise<ExperimentSession>;
  setResponseFeedback?(id: string, target: ExperimentResponseTarget, value: ResponseFeedback, signal: AbortSignal): Promise<ExperimentSession>;
  getResponseTrace?(id: string, target: ExperimentResponseTarget, signal: AbortSignal): Promise<ExperimentTrace>;
  getRunArtifact?(id: string, target: ExperimentResponseTarget, artifactId: string, signal: AbortSignal): Promise<ChatArtifact>;
  getResponseDebug?(id: string, target: ExperimentResponseTarget, signal: AbortSignal): Promise<ExperimentTraceDebug[]>;
  promoteResponse?(id: string, target: ExperimentResponseTarget, draft: ExperimentPromotionDraft, signal: AbortSignal): Promise<ExperimentPromotedAgent>;
  checkPromotion?(id: string, target: ExperimentResponseTarget, signal: AbortSignal): Promise<ExperimentPromotedAgent | null>;
  validateEvaluation?(id: string, draft: ExperimentValidationDraft, key: string, signal: AbortSignal): Promise<ExperimentEvaluation>;
  retryLane?(id: string, turnId: string, slotId: string, signal: AbortSignal): Promise<ExperimentSession>;
  sendPrompt(id: string, prompt: string, signal: AbortSignal, publish?: (turn: Turn) => void): Promise<ExperimentSession>;
  getSeed?(seed: AgentLabSeedRequest, signal: AbortSignal): Promise<{ prompt: string; response: string }>;
  updateRecommendations?(id: string, change: ExperimentRecommendationChange, signal: AbortSignal): Promise<ExperimentSession>;
  retire?(): void;
}

export class ExperimentUnavailable extends Error {}

export function validExperimentId(value: unknown): value is string {
  return typeof value === "string" && /^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,255}$/.test(value);
}

export function recordedScope(scope: ConversationInfo["creation_scope"]): string {
  if (scope.status === "partition_only") return "Scope path unavailable";
  if (scope.status !== "recorded") return "Scope not recorded";
  return scope.path.map(segment => segment.display_name || `${segment.scope_type} ${segment.scope_id}`).join(" / ");
}

export function experimentEvaluationPath(link: ExperimentEvaluation) {
  const query = new URLSearchParams({ run: link.run });
  if (link.attempt) query.set("answer", link.attempt);
  return `/lab/evals?${query}`;
}

export function readEvaluationReference(value: unknown): ExperimentEvaluation | undefined {
  if (typeof value !== "object" || value === null || !("run_id" in value) || !validExperimentId(value.run_id)) return;
  const attempt = "attempt_id" in value && validExperimentId(value.attempt_id) ? value.attempt_id : undefined;
  const candidateIds = "candidate_ids" in value && Array.isArray(value.candidate_ids) && value.candidate_ids.every(validExperimentId)
    ? value.candidate_ids : undefined;
  return { run: value.run_id, ...(attempt ? { attempt } : {}), ...(candidateIds ? { candidateIds } : {}) };
}

export function seedFromSearch(search: string): AgentLabSeedRequest | null {
  const query = new URLSearchParams(search);
  const conversation = query.get("source_conversation_id"), assistant = query.get("source_assistant_part_id");
  const user = query.get("source_user_part_id"), agent = query.get("source_agent_id");
  if (![conversation, assistant, user, agent].every(validExperimentId)) return null;
  return { source_conversation_id: conversation!, source_assistant_part_id: assistant!, source_user_part_id: user!, source_agent_id: agent! };
}

export function setupCandidateIds(kind: ExperimentKind, agentId: string) {
  return Array.from({ length: kind === "agents" ? 1 : kind === "configurations" ? 2 : 3 }, () => agentId);
}

export function validateSetup(setup: ExperimentSetup, candidates: readonly ExperimentCandidate[]) {
  const title = setup.title.trim();
  if ([...title].length > maxExperimentTitle || setup.candidateIds.length < 1 ||
      setup.candidateIds.length > maxExperimentCandidates ||
      (setup.kind === "agents" ? new Set(setup.candidateIds).size !== setup.candidateIds.length :
        new Set(setup.candidateIds).size !== 1 || setup.candidateIds.length < 2) ||
      setup.candidateIds.some(id => !candidates.some(candidate => candidate.id === id && candidate.available))) {
    throw new Error("Choose between one and three available candidate runs and a name of 120 characters or fewer.");
  }
  return title;
}

export function canEditExperiment(session: Pick<ExperimentSession, "access" | "readOnly">) {
  return !session.readOnly && (session.access === "owner" || session.access === "editor");
}


export function evaluatedCandidate(search: string, references: readonly ExperimentEvaluation[]) {
  const query = new URLSearchParams(search);
  const run = query.get("evaluation_run_id"), position = query.get("candidate_position");
  if (!run || position === null || !/^(0|[1-9][0-9]*)$/.test(position)) return;
  return references.find(reference => reference.run === run)?.candidateIds?.[Number(position)];
}

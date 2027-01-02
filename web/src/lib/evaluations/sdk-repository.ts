import { jsonValue } from "../json-values.ts";
import { authoringAgents, authoringArtifacts, authoringEvents } from "../core-authoring.ts";
import {
  listJudgeReviewsApiV1EvalsRunsRunIdJudgeReviewsGet,
  reviewJudgeAttemptApiV1EvalsRunsRunIdJudgeAttemptsAttemptIdReviewPut,
  showJudgeCalibrationApiV1EvalsRunsRunIdJudgeCalibrationGet,
  createEvaluationQuestionSetApiV1EvalsQuestionSetsPost,
  getArtifactApiV1ArtifactsArtifactIdGet,
  getConversationInfoViewApiV1ConversationsConversationIdInfoGet,
  getConversationTimelineApiV1ConversationsConversationIdTimelineGet,
  rerunEvaluationQuestionApiV1EvalsRunsRunIdQuestionsQuestionIdRerunPost,
  rerunEvaluationJudgeAttemptApiV1EvalsRunsRunIdJudgeAttemptsJudgeAttemptIdRerunPost,
  rerunEvaluationCandidateAttemptApiV1EvalsRunsRunIdCandidateAttemptsAttemptIdRerunPost,
  listArtifactTypesApiV1ArtifactTypesGet,
  replaceEvaluationQuestionSetApiV1EvalsQuestionSetsQuestionSetIdPut,
  saveEvaluationQuestionSetItemApiV1EvalsQuestionSetsQuestionSetIdQuestionsItemIdPut,
  validateEvaluationConfigurationApiV1EvalsRunsRunIdConfigurationsCandidatePositionValidatePost,
  adoptEvaluationConfigurationApiV1EvalsRunsRunIdConfigurationsCandidatePositionAdoptPost,
  cancelEvaluationRunApiV1EvalsRunsRunIdCancelPost,
  deleteEvaluationQuestionSetApiV1EvalsQuestionSetsQuestionSetIdDelete,
  getEvaluationQuestionSetApiV1EvalsQuestionSetsQuestionSetIdGet,
  getEvaluationRunReportApiV1EvalsRunsRunIdReportGet,
  getSettingsApiV1SettingsGet,
  improveEvaluationInLabApiV1EvalsRunsRunIdAttemptsAttemptIdLabPost,
  listAgentLabCandidatesApiV1AgentLabCandidatesGet,
  listAvailableModelsApiV1ModelsGet,
  listEvaluationEnvironmentsApiV1EvalsEnvironmentsGet,
  listEvaluationQuestionSetsApiV1EvalsQuestionSetsGet,
  listEvaluationRunsApiV1EvalsRunsGet
} from "@es-agentflow/sdk";
import { workspaceSession, type WorkspaceSession } from "../core-session.ts";
import { scopedCoreSession } from "../scoped-core-session.ts";
import { principalId } from "../agents/grant.ts";
import { hasSessionAuthorization } from "../local-session.ts";
import { artifactText, nativeChatArtifactTypes } from "../chat-artifact-data.ts";
import { chatObject, chatShowsReasoning } from "../chat-configuration.ts";
import { createSwrCache } from "../query-cache.ts";
import { projectSavedConversationTimeline } from "../sdk-chat-repository.ts";
import { savedChatArtifactReads } from "../sdk-chat-artifact-reads.ts";
import { parseArtifactTypeSummary, parseArtifact } from "../responses/artifacts.ts";
import { parseConversationTimeline, parseConversationDiagnostics } from "../responses/conversations.ts";
import { parseAgentLabCandidateListResponse, type AgentLabCandidate } from "../responses/evaluations.ts";
import { parseModelInfo } from "../responses/models.ts";
import { AgentFlowError } from "../responses/errors.ts";
import type { ConversationTimeline } from "../responses/conversations.ts";
import type {
  CaseInput, BulkPreflight, CandidateReport, CatalogPage, Environment, EvaluationTranscript, EvaluationsRepository, Metric, MockTemplate, MockTool,
  ModelConfig, MonthlyBudget, Preflight, QuestionAnswers, QuestionSet, Report, Run, RunInput, RunSummary, Viewer,
} from "./contracts.ts";
import { judgeAgentId, evalImproverId, reviewNextStep, EvaluationQuestionSetError, runStatuses } from "./contracts.ts";
import { attempts, canEditQuestionSet, canRetry, confirmsQuestionSave, questionInput, questionSetInput, runActive, sameQuestionSetContent, sameQuestionSetRevision, supportsQuestionSave, validCap, validInput } from "./state.ts";

const root = "/api/v1/evals";
const pageSize = 50;
function validatedId(id: string) {
  if (!id.trim() || id === "." || id === ".." || /[\u0000-\u001f\u007f]/.test(id)) invalid();
  return id;
}
function part(id:string){
  return encodeURIComponent(validatedId(id));
}
const runPath = (id: string) => `${root}/runs/${part(id)}`;

export class EvaluationUnavailable extends Error {
  constructor() { super("Evaluations are unavailable in this workspace."); }
}

function invalid(): never { throw new Error("The evaluation response could not be verified."); }
function transcriptInfoAccess(timeline: ConversationTimeline, entries: EvaluationTranscript["entries"]): EvaluationTranscript["infoAccess"] {
  const { owner_user_id: ownerId } = timeline.conversation;
  const owner = chatObject(timeline.conversation.owner_principal);
  const ownerName = owner?.principal_id === ownerId && typeof owner?.display_name === "string" ? owner.display_name : undefined;
  const settled = new Set(entries.filter(entry => entry.kind === "assistant" && entry.status !== "pending").map(entry => entry.id));
  for (let index = timeline.messages.length - 1; index >= 0; index--) {
    const message = timeline.messages[index]!;
    if (message.role !== "assistant" || typeof message.id !== "string" || !settled.has(message.id)) continue;
    const percentage = chatObject(message.metadata)?.context_usage_percentage;
    if (typeof percentage === "number" && Number.isFinite(percentage)) {
      return { ownerId, ownerName, contextUtilization: percentage };
    }
  }
  return { ownerId, ownerName };
}
function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) invalid();
  return value as Record<string, unknown>;
}
function list(value: unknown): unknown[] { return Array.isArray(value) ? value : invalid(); }
function text(value: unknown): string { return typeof value === "string" && value.trim() ? value : invalid(); }
function integer(value: unknown) {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : invalid();
}
function unique(ids: string[]) { if (new Set(ids).size !== ids.length) invalid(); }
function status(value: unknown) { if (!runStatuses.some(status => status === value)) invalid(); }

function verifyCase(value: unknown, incomplete = false) {
  const item = record(value), turns = list(item.turns);
  if (item.tool_effects_mode != null && item.tool_effects_mode !== "isolated" && item.tool_effects_mode !== "live") invalid();
  if (!turns.length) invalid();
  for (const turn of turns.map(record)) {
    text(turn.question);
    if (!incomplete || turn.expected_answer !== "") text(turn.expected_answer);
    for (const key of ["required_tool_calls", "forbidden_tool_calls"]) if (turn[key] !== undefined) list(turn[key]).map(text);
  }
  if (item.tool_mocks !== undefined) list(item.tool_mocks).map(record).forEach(mock => {
    text(mock.tool_id); text(mock.tool_name); text(mock.contract_hash);
    if (!Object.hasOwn(mock, "response")) invalid();
  });
}
function verifyModel(value: unknown) {
  const model = record(value);
  text(model.model_id);
  text(record(model.reasoning).mode);
}
function parseSet(value: unknown, id?: string) {
  const set = record(value);
  if (id !== undefined && set.id !== id) invalid();
  text(set.id);
  text(set.name);
  if (set.source === "user") text(set.owner_user_id);
  else if (set.source !== "packaged" || set.owner_user_id !== null) invalid();
  const questions = list(set.questions).map(record);
  questions.forEach(item => verifyCase(item));
  if (set.incomplete_questions !== undefined) {
    for (const item of list(set.incomplete_questions)) {
      if (set.source !== "packaged") invalid();
      verifyCase(item, true);
    }
  }
  const parsed = value as QuestionSet;
  if (set.question_item_ids == null) return parsed;
  const ids = list(set.question_item_ids).map(text);
  if (ids.length !== questions.length) invalid();
  unique(ids);
  return { ...parsed, questions: parsed.questions.map((question, index) => ({ ...question, id: ids[index] })) };
}
function verifyRunBase(run: Record<string, unknown>, id?: string) {
  if (id !== undefined && run.id !== id) invalid();
  text(run.id);
  if (run.name != null) text(run.name);
  text(run.owner_user_id);
  status(run.status);
  if (!Number.isFinite(Date.parse(text(run.created_at))) || !Number.isFinite(Date.parse(text(run.updated_at)))) invalid();
  unique(list(run.question_set_ids).map(text));
  verifyModel(run.judge);
  if (run.source_evaluation !== undefined && run.source_evaluation !== null) {
    const source = record(run.source_evaluation);
    text(source.session_id);
    text(source.run_id);
  }
}
function verifyVerdict(value: unknown) {
  if (value === null) return;
  const verdict = record(value);
  if (verdict.verdict !== "pass" && verdict.verdict !== "fail") invalid();
  text(verdict.reason);
}
function parseRun(value: unknown, id?: string) {
  const run = record(value);
  verifyRunBase(run, id);
  if (run.answers_omitted !== undefined && typeof run.answers_omitted !== "boolean") invalid();
  const questions = list(run.questions).map(record);
  unique(questions.map(question => text(question.id)));
  const ids: string[] = [];
  for (const question of questions) {
    verifyCase(question);
    for (const attempt of list(question.candidate_attempts).map(record)) {
      if (attempt.question_id !== question.id) invalid();
      ids.push(text(attempt.id));
      text(attempt.agent_id);
      text(attempt.status);
      integer(attempt.candidate_position);
      integer(attempt.attempt_number);
      text(record(attempt.reasoning).mode);
      for (const judge of list(attempt.judge_attempts).map(record)) {
        ids.push(text(judge.id));
        if (judge.candidate_attempt_id !== undefined && judge.candidate_attempt_id !== attempt.id) invalid();
        text(judge.status);
        integer(judge.attempt_number);
        verifyModel(judge);
        verifyVerdict(judge.verdict);
      }
    }
  }
  unique(ids);
  return value as Run;
}
function nullableText(value: unknown) { if (value !== null && typeof value !== "string") invalid(); }
export function parseQuestionAnswers(value: unknown, run: Run, questionId: string): QuestionAnswers {
  const body = record(value);
  if (body.run_id !== run.id || body.question_id !== questionId) invalid();
  const question = run.questions.find(item => item.id === questionId);
  if (!question) invalid();
  const known = new Map(question.candidate_attempts.map(attempt => [attempt.id, attempt]));
  const rows = list(body.attempts).map(record);
  unique(rows.map(row => text(row.id)));
  let stale = false;
  const attempts = rows.flatMap(row => {
    text(row.status);
    integer(row.candidate_position);
    integer(row.attempt_number);
    nullableText(row.candidate_answer);
    nullableText(row.error);
    if (row.failed_turn !== null) integer(row.failed_turn);
    const judges = list(row.judge_attempts).map(record);
    for (const judge of judges) {
      text(judge.id);
      text(judge.status);
      integer(judge.attempt_number);
      verifyVerdict(judge.verdict);
      nullableText(judge.error);
      if (judge.turn_verdicts !== null) list(judge.turn_verdicts).map(record).forEach(turn => { text(turn.verdict); text(turn.reason); });
    }
    const attempt = known.get(row.id as string);
    if (!attempt) { stale = true; return []; }
    if (attempt.candidate_position !== row.candidate_position || attempt.attempt_number !== row.attempt_number) invalid();
    return [row as unknown as QuestionAnswers["attempts"][number]];
  });
  return { run_id: run.id, question_id: questionId, attempts, ...(stale ? { stale } : {}) };
}
function parseSummary(value: unknown) {
  const row = record(value);
  verifyRunBase(row);
  integer(row.question_count);
  integer(row.candidate_attempt_count);
  integer(row.completed_candidate_attempt_count);
  return value as RunSummary;
}
function verifyMetric(metric: unknown): Metric {
  const item = record(metric);
  if (item.value !== null && (typeof item.value !== "number" || !Number.isFinite(item.value))) invalid();
  text(item.unit);
  text(item.status);
  return item as unknown as Metric;
}
function parseReport(value: unknown, run: Run): Report {
  const report = record(value);
  if (report.run_id !== run.id) invalid();
  status(report.status);
  const questionIds = new Set(run.questions.map(question => question.id));
  for (const question of list(report.questions).map(record)) {
    if (!questionIds.delete(text(question.question_id))) invalid();
  }
  if (questionIds.size) invalid();
  const positions = new Set(attempts(run).map(attempt => attempt.candidate_position));
  for (const config of list(report.candidates).map(record)) {
    if (!positions.delete(integer(config.candidate_position))) invalid();
    for (const key of ["planned_task_success", "conditional_accuracy", "scoring_coverage", "cost", "latency", "tokens"] satisfies (keyof CandidateReport)[]) verifyMetric(config[key]);
  }
  verifyMetric(report.total_cost);
  verifyMetric(report.total_execution_time);
  return value as Report;
}
function parsePage<T extends { id: string }>(value: unknown, key: string, cursor: string | null, parse: (item: unknown) => T): CatalogPage<T> {
  const data = record(value);
  const rows = list(data[key]).map(parse);
  unique(rows.map(row => row.id));
  if (typeof data.has_more !== "boolean" || data.has_more && !rows.length) invalid();
  if (!data.has_more) return { rows, next: null };
  const next = text(data.next_cursor);
  if (next === cursor) invalid();
  return { rows, next };
}
function parseMonthlyBudget(value: unknown) {
  const result = record(value);
  if (result.budget_status !== "available" && result.budget_status !== "unavailable") invalid();
  for (const budget of [result.shared_budget, result.user_budget]) {
    if (budget != null) text(record(budget).remaining_usd);
  }
  return result;
}
function admission(value: unknown) {
  const result = parseMonthlyBudget(value);
  verifyModel(result.judge);
  return result;
}
function modelRequest<T extends ModelConfig>(model: T): T {
  return model.reasoning.mode === "default" ? { ...model, reasoning: { mode: "omitted" } } : model;
}
function wireQuestion({tool_mocks,...question}:CaseInput) {
  return {...question,...(tool_mocks && {tool_mocks:tool_mocks.map(mock=>({...mock,response:jsonValue(mock.response)}))})};
}
function judgeRequestBody<T extends { judge?: ModelConfig }>(input: T): T {
  return input.judge ? { ...input, judge: modelRequest(input.judge) } : input;
}
function runRequestBody(input: RunInput) {
  const normalized = judgeRequestBody({ ...input, candidates: input.candidates.map(modelRequest) });
  if (!validInput(normalized)) throw new Error("Complete the evaluation setup.");
  const { name, max_cost_usd, ...body } = normalized;
  const runName = name?.trim();
  return {
    ...body,
    ...(runName ? { name: runName } : {}),
    ...(max_cost_usd !== null ? { max_cost_usd } : {}),
  };
}
function responseCode(error: unknown) { return error instanceof AgentFlowError ? error.status_code : undefined; }
function conflictingQuestionSetId(error: unknown) {
  if (!(error instanceof AgentFlowError)) return;
  const { body } = error;
  if (!body || typeof body !== "object") return;
  if (!("code" in body) || body.code !== "question_set_idempotency_conflict" || !("details" in body)) return;
  const { details } = body;
  if (details && typeof details === "object" && "question_set_id" in details &&
      typeof details.question_set_id === "string" && details.question_set_id.trim()) return details.question_set_id;
}
function missingRoute(error: unknown) {
  if (!(error instanceof AgentFlowError)) return false;
  const body = error.body;
  return [405, 501].includes(error.status_code ?? 0) || error.status_code === 404 &&
    (body === null || typeof body !== "object" || !("detail" in body) || body.detail === "Not Found");
}

export function createSdkEvaluationsRepository(options: {
  client: WorkspaceSession;
  admin: boolean;
  expectedTenant?: string;
  fetch?: typeof fetch;
}): EvaluationsRepository {
  const lifetime = new AbortController();
  const key = crypto.randomUUID();
  const unscoped = (headers: Record<string, string>) =>
    Object.fromEntries(Object.entries(headers).filter(([name]) => !name.toLowerCase().startsWith("x-agentflow-scope-")));
  const extra_headers = unscoped(options.client.transport.extra_headers);
  const tenant = options.expectedTenant ?? new Headers(extra_headers).get("x-agentflow-tenant");
  let binding: string | undefined;
  const reviewKey = (id: string) => `evaluation-review:${binding}:${id}`;
  const setupCache = createSwrCache<Awaited<ReturnType<EvaluationsRepository["setup"]>>>({ ttlMs: 60_000, maxEntries: 2 });
  const agentCatalogCache = createSwrCache<AgentLabCandidate[]>({ ttlMs: 60_000, maxEntries: 1 });
  const environmentsCache = createSwrCache<Environment[]>({ ttlMs: 60_000, maxEntries: 2 });
  const mockToolsCache = createSwrCache<MockTool[]>({ ttlMs: 60_000, maxEntries: 20 });
  const mockTemplateCache = createSwrCache<MockTemplate>({ ttlMs: 300_000, maxEntries: 50 });
  const terminalRunCache = createSwrCache<Run>({ ttlMs: 60_000, maxEntries: 30 });
  const terminalReportCache = createSwrCache<Report>({ ttlMs: 60_000, maxEntries: 30 });
  const conversationCache = createSwrCache<Awaited<ReturnType<EvaluationsRepository["conversation"]>>>({ ttlMs: 300_000, maxEntries: 50 });
  const runEpochs = new Map<string, number>();
  function invalidateRun(id: string) {
    runEpochs.set(id, (runEpochs.get(id) ?? 0) + 1);
    terminalRunCache.invalidate(id);
    terminalReportCache.clear();
  }
  function clearSetupCaches() {
    setupCache.clear();
    agentCatalogCache.clear();
  }
  function clearCaches() {
    clearSetupCaches();
    environmentsCache.clear();
    mockToolsCache.clear();
    mockTemplateCache.clear();
    terminalRunCache.clear();
    terminalReportCache.clear();
    conversationCache.clear();
    runEpochs.clear();
  }
  function bindCaches(owner: string) {
    setupCache.setOwner(owner);
    agentCatalogCache.setOwner(owner);
    environmentsCache.setOwner(owner);
    mockToolsCache.setOwner(owner);
    mockTemplateCache.setOwner(owner);
    terminalRunCache.setOwner(owner);
    terminalReportCache.setOwner(owner);
    conversationCache.setOwner(owner);
  }
  const retire = () => { clearCaches(); lifetime.abort(); };
  type EvaluationClient = ReturnType<typeof buildSdk>;
  function agentCatalog(sdkFor: (signal: AbortSignal) => EvaluationClient, signal: AbortSignal) {
    return agentCatalogCache.read("candidates", signal, async shared => parseAgentLabCandidateListResponse((await listAgentLabCandidatesApiV1AgentLabCandidatesGet(sdkFor(shared).request())).data).candidates);
  }

  function buildSdk(headers: Record<string, string>, activeSignal: AbortSignal) {
    const dispatch:typeof fetch=async(input,init)=>{
      activeSignal.throwIfAborted();
      const response=await (options.fetch??fetch)(input,{...init,cache:"no-store",signal:init?.signal?AbortSignal.any([activeSignal,init.signal]):activeSignal});
      activeSignal.throwIfAborted();
      return response;
    };
    const strategy={
      headers:async()=>headers,
      refresh:async()=>{throw new Error("Your evaluation session expired. Retry after signing in.");},
    };
    const session = workspaceSession(options.client.endpoint, strategy, extra_headers, options.client.transport.timeout);
    const request=scopedCoreSession(session,null,dispatch)(activeSignal);
    return {request,client:request().client};
  }

  async function withClient<T>(
    signal: AbortSignal,
    operation: (sdk: EvaluationClient, viewer: Viewer, fence: AbortSignal, sdkFor: (shared: AbortSignal) => EvaluationClient, settings: unknown) => Promise<T>,
  ): Promise<T> {
    const fence = AbortSignal.any([lifetime.signal, signal]);
    fence.throwIfAborted();
    const headers = unscoped(await options.client.auth.headers());
    fence.throwIfAborted();
    const authHeaders = new Headers(headers);
    const bearer = /^Bearer (\S+)$/i.exec(authHeaders.get("Authorization") ?? "")?.[1];
    if (!hasSessionAuthorization(options.client, authHeaders) || authHeaders.has("x-agentflow-tenant")) {
      throw new Error("Your evaluation session could not be verified.");
    }
    const sdk = buildSdk(headers, fence);
    const sdkFor = (shared: AbortSignal) => buildSdk(headers, AbortSignal.any([lifetime.signal, shared]));
    const facts = record((await getSettingsApiV1SettingsGet(sdk.request())).data);
    const tenantName = text(facts.tenant_name);
    const userId = text(facts.user_id ?? (bearer ? principalId(bearer, options.client.auth.principalProvider) : undefined));
    const next = JSON.stringify([tenantName, userId]);
    if (tenant !== null && tenant !== tenantName) {
      retire();
      throw new EvaluationUnavailable();
    }
    if (binding !== undefined && binding !== next) {
      retire();
      throw new Error("Your evaluation workspace changed.");
    }
    binding = next;
    bindCaches(next);
    try {
      const result = await operation(sdk, { userId, admin: options.admin }, fence, sdkFor, facts.settings);
      fence.throwIfAborted();
      return result;
    } catch (error) {
      fence.throwIfAborted();
      if (missingRoute(error)) throw new EvaluationUnavailable();
      throw error;
    }
  }

  function requireConversation(run: Run, id: string) {
    if (!id || !attempts(run).some(attempt => attempt.conversation_id === id || attempt.judge_attempts.some(judge => judge.conversation_id === id))) invalid();
  }
  async function questionSet(sdk:EvaluationClient,id:string){
    return (await getEvaluationQuestionSetApiV1EvalsQuestionSetsQuestionSetIdGet({...sdk.request(),path:{question_set_id:validatedId(id)}})).data;
  }
  async function editable(sdk: EvaluationClient, viewer: Viewer, id: string, signal: AbortSignal) {
    const saved = parseSet(await questionSet(sdk,id), id);
    if (!canEditQuestionSet(saved, viewer)) throw new Error("Only the creator or a tenant admin may change this question set.");
    return saved;
  }
  const summaryParams = { answers: "omit" } as const;
  async function currentRun(sdk: EvaluationClient, run: Run, signal: AbortSignal) {
    return parseRun((await sdk.client.get({ ...sdk.request(), url: runPath(run.id), query: summaryParams })).data, run.id);
  }
  const repository: EvaluationsRepository = {
    key, retire,
    reviews: {
      prepare: (run, split, signal, labels) => withClient(signal, async sdk =>
        parseSet((await sdk.client.post({ ...sdk.request(), url: `${runPath(run)}/review-set`,
          body: { split, ai_labels: labels } })).data)),
      reserve: (run, signal) => withClient(signal, async sdk =>
        parseSet((await sdk.client.post({ ...sdk.request(), url: `${runPath(run)}/judge-holdout` })).data)),
      list: (run, signal) => withClient(signal, async sdk =>
        (await listJudgeReviewsApiV1EvalsRunsRunIdJudgeReviewsGet({ ...sdk.request(), path: { run_id: validatedId(run) } })).data),
      save: (run, judge, body, signal) => withClient(signal, async sdk =>
        (await reviewJudgeAttemptApiV1EvalsRunsRunIdJudgeAttemptsAttemptIdReviewPut({
          ...sdk.request(), path: { run_id: validatedId(run), attempt_id: validatedId(judge) }, body,
        })).data),
      calibration: (run, signal) => withClient(signal, async sdk =>
        (await showJudgeCalibrationApiV1EvalsRunsRunIdJudgeCalibrationGet({ ...sdk.request(), path: { run_id: validatedId(run) } })).data),
    },
    viewer: signal => withClient(signal, async (_sdk, viewer) => viewer),
    runs: (cursor, signal) => withClient(signal, async (sdk, _viewer, signal) => {
      const value = (await listEvaluationRunsApiV1EvalsRunsGet({...sdk.request(),query:{limit:pageSize,...(cursor === null ? {} : {cursor})}})).data;
      return parsePage(value, "runs", cursor, parseSummary);
    }),
    run: (id, signal) => withClient(signal, async (sdk, _viewer, signal) => {
      const cached = terminalRunCache.peek(id);
      if (cached) return cached;
      const startEpoch = runEpochs.get(id) ?? 0;
      const parsed = parseRun((await sdk.client.get({ ...sdk.request(), url: runPath(id), query: summaryParams })).data, id);
      if (!runActive(parsed) && (runEpochs.get(id) ?? 0) === startEpoch) terminalRunCache.set(id, parsed);
      return parsed;
    }),
    reviewConversation(id) {
      if (!binding || !options.admin) return null;
      try { return localStorage.getItem(reviewKey(id)); }
      catch { return null; }
    },
    startImprovement: (run, signal, judgeSetId) => withClient(signal, async ({ request }, viewer) => {
      const id = run.id;
      if (!viewer.admin || !/^eval_[a-f0-9]{24}$/.test(id)) throw new EvaluationUnavailable();
      const setup = await repository.setup(signal);
      const model = improvementModel(setup, run);
      if (!model) throw new EvaluationUnavailable();
      const origin = { origin_type: "user_chat" as const, origin_metadata: { surface: "evaluations", run_id: id } };
      const target = judgeSetId
        ? `Improve the judge using the prepared development reviews. Inspect question_set_id=${judgeSetId} with agent_id=${judgeAgentId}. Launch with question_set_ids containing that set.`
        : `Improve the ${run.questions[0]?.turns[0]?.reviewed_turn_count ? "judge" : "agent"} evaluated in ${id}. Inspect and reuse source_run_id for matched comparisons.`;
      const prompt = `${target} Work autonomously within the workspace budget. Compare distinct approaches supported by the evidence. Choose an economical alternative model with unchanged instructions if the budget covers development and your reply. Stop on an incomplete run and explain the gap. launch_eval_run includes the saved baseline. Name candidates by what changes. Wait for completion and check reproducibility. Use development examples only. Leave independent testing to the user. Do not propose adoption on incomplete or development-only evidence. Leave the saved agent unchanged. ${reviewNextStep}`;
      for await (const event of authoringEvents(request, evalImproverId, null, prompt, crypto.randomUUID(), origin, model as import("@es-agentflow/sdk").BaseAgentRequest["model"])) {
        if (event.type === "stream_run_started" && event.run_id && event.conversation_id) {
          try { localStorage.setItem(reviewKey(id), event.conversation_id); }
          catch {}
          return event.conversation_id;
        }
        if (event.type === "error") break;
      }
      throw new EvaluationUnavailable();
    }),
    report: (run, signal) => withClient(signal, async (sdk, _viewer, signal, sdkFor) => {
      if (!runActive(run) && !attempts(run).some(attempt => Boolean(attempt.metrics?.held_usd))) {
        const key = `${run.id}:${run.updated_at}`;
        return terminalReportCache.read(key, signal, async shared =>
          parseReport((await getEvaluationRunReportApiV1EvalsRunsRunIdReportGet({...sdkFor(shared).request(),path:{run_id:validatedId(run.id)}})).data, run),
        );
      }
      return parseReport((await getEvaluationRunReportApiV1EvalsRunsRunIdReportGet({...sdk.request(),path:{run_id:validatedId(run.id)}})).data, run);
    }),
    answers: (run, questionId, signal) => withClient(signal, async (sdk, _viewer, signal) =>
      parseQuestionAnswers((await sdk.client.get({ ...sdk.request(), url: `${runPath(run.id)}/questions/${part(questionId)}/answers` })).data, run, questionId),
    ),
    sets: (cursor, signal) => withClient(signal, async (sdk, _viewer, signal) => {
      const value = (await listEvaluationQuestionSetsApiV1EvalsQuestionSetsGet({...sdk.request(),query:{limit:pageSize,...(cursor === null ? {} : {cursor})}})).data;
      return parsePage(value, "question_sets", cursor, item => parseSet(item));
    }),
    questionSet: (id, signal) => withClient(signal, async (sdk, _viewer, signal) => {
      try { return parseSet(await questionSet(sdk,id), id); }
      catch (error) {
        const status = responseCode(error);
        if (status === 404 && !missingRoute(error)) throw new EvaluationQuestionSetError("missing", id);
        if (status === 401 || status === 403) throw new EvaluationQuestionSetError("access", id);
        throw error;
      }
    }),
    environments: signal => withClient(signal, async (_sdk, _viewer, signal, sdkFor) =>
      environmentsCache.read("environments", signal, async shared => {
        const environments = list(record((await listEvaluationEnvironmentsApiV1EvalsEnvironmentsGet(sdkFor(shared).request())).data).environments);
        for (const value of environments.map(record)) {
          text(value.name);
          list(value.mocked_tools).map(text);
          if (value.live_tools !== null) list(value.live_tools).map(text);
        }
        return environments as Environment[];
      }),
    ),
    mockTools: (agentId, signal) => withClient(signal, async (_sdk, _viewer, signal, sdkFor) =>
      mockToolsCache.read(agentId ?? "__all__", signal, async shared => {
        const active=sdkFor(shared);
        const tools = list((await active.client.get({ ...active.request(), url: root + "/mock-tools", query: agentId ? { agent_id:agentId } : {} })).data);
        for (const item of tools.map(record)) { text(item.tool_id); text(item.tool_name); text(item.label); }
        return tools as MockTool[];
      }),
    ),
    mockTemplate: (id, signal) => withClient(signal, async (_sdk, _viewer, signal, sdkFor) =>
      mockTemplateCache.read(id, signal, async shared => {
        const active=sdkFor(shared);
        const value = record((await active.client.get({ ...active.request(), url: root + "/mock-tools/" + part(id) })).data);
        if (value.tool_id !== id || typeof value.is_mcp !== "boolean" || !Object.hasOwn(value, "response")) invalid();
        text(value.tool_name); text(value.contract_hash);
        return value as unknown as MockTemplate;
      }),
    ),
    saveQuestion: (baseline, itemId, question, signal) => withClient(signal, async (sdk, viewer, signal) => {
      if (!canEditQuestionSet(baseline, viewer)) throw new EvaluationQuestionSetError("access", baseline.id);
      if (!supportsQuestionSave(baseline)) throw new EvaluationQuestionSetError("unavailable", baseline.id);
      const input = questionInput(question);
      if (!input) throw new Error("Complete the question before saving.");
      try {
        const response = (await saveEvaluationQuestionSetItemApiV1EvalsQuestionSetsQuestionSetIdQuestionsItemIdPut({...sdk.request(),path:{question_set_id:validatedId(baseline.id),item_id:validatedId(itemId)},
          body: {
            expected_updated_at: text(baseline.updated_at),
            create: !baseline.questions.some(item => item.id === itemId),
            question: wireQuestion(input),
          },
        })).data;
        const current = parseSet(response, baseline.id);
        if (!confirmsQuestionSave(current, baseline, itemId, input)) throw new Error("Unexpected saved question.");
        return current;
      } catch (error) {
        const status = responseCode(error);
        if (missingRoute(error)) throw new EvaluationQuestionSetError("unavailable", baseline.id);
        if (status === 409 || status === 404) throw new EvaluationQuestionSetError("conflict", baseline.id);
        if (status === 401 || status === 403) throw new EvaluationQuestionSetError("access", baseline.id);
        if (status && status >= 400 && status < 500 && status !== 408) throw error;
        throw new EvaluationQuestionSetError("unconfirmed", baseline.id);
      }
    }),
    saveSet: (id, input, signal, { baseline, idempotencyKey } = {}) => withClient(signal, async (sdk, viewer, signal) => {
      const normalized = questionSetInput(input);
      if (!normalized) throw new Error("Enter a name, a question and an expected answer for each turn.");
      const body={...normalized,questions:normalized.questions.map(wireQuestion)};
      if (id !== null) {
        const current = await editable(sdk, viewer, id, signal);
        if (baseline && !sameQuestionSetRevision(current, baseline)) throw new EvaluationQuestionSetError("conflict", id);
      } else if (idempotencyKey) {
        const catalog = record((await listEvaluationQuestionSetsApiV1EvalsQuestionSetsGet({...sdk.request(),query:{limit:1}})).data);
        if (catalog.supports_idempotent_create !== true) throw new EvaluationQuestionSetError("unavailable");
      }
      let savedId = id ?? undefined;
      try {
        const response = id !== null
          ? (await replaceEvaluationQuestionSetApiV1EvalsQuestionSetsQuestionSetIdPut({ ...sdk.request(), path:{question_set_id:validatedId(id)},body:supportsQuestionSave(baseline) ? {...body,expected_updated_at:baseline?.updated_at} : body })).data
          : (await createEvaluationQuestionSetApiV1EvalsQuestionSetsPost({ ...sdk.request(), body,headers:idempotencyKey?{"Idempotency-Key":idempotencyKey}:undefined })).data;
        savedId = parseSet(response, savedId).id;
      } catch (error) {
        const status = responseCode(error);
        if (status === 409) throw new EvaluationQuestionSetError("conflict", savedId ?? conflictingQuestionSetId(error));
        if (status === 410 && id === null && idempotencyKey) throw new EvaluationQuestionSetError("deleted");
        if (status && status >= 400 && status < 500 && status !== 408) throw error;
        throw new EvaluationQuestionSetError("unconfirmed", savedId);
      }
      let saved: QuestionSet;
      try { saved = parseSet(await questionSet(sdk,savedId), savedId); }
      catch { throw new EvaluationQuestionSetError("unconfirmed", savedId); }
      const reserved = body.questions.filter(q => q.turns[0]?.review_split === "holdout");
      if (id === null && reserved.length && reserved.length < body.questions.length) {
        if (!saved.holdout_set_id) throw new EvaluationQuestionSetError("conflict", savedId);
        let testSet: QuestionSet;
        try { testSet = parseSet(await questionSet(sdk, saved.holdout_set_id), saved.holdout_set_id); }
        catch { throw new EvaluationQuestionSetError("unconfirmed", savedId); }
        if (!sameQuestionSetContent(testSet, { ...body, questions: reserved })) throw new EvaluationQuestionSetError("conflict", savedId);
        body.questions = body.questions.filter(q => q.turns[0]?.review_split !== "holdout");
      }
      if (!sameQuestionSetContent(saved, body)) throw new EvaluationQuestionSetError("conflict", savedId);
      return saved;
    }),
    deleteSet: (id, signal) => withClient(signal, async (sdk, viewer, signal) => {
      await editable(sdk, viewer, id, signal);
      (await deleteEvaluationQuestionSetApiV1EvalsQuestionSetsQuestionSetIdDelete({...sdk.request(),path:{question_set_id:validatedId(id)}})).data;
      try {
        await questionSet(sdk,id);
      } catch (error) {
        if (responseCode(error) === 404 && !missingRoute(error)) return;
        throw error;
      }
      throw new Error("Deletion could not be confirmed.");
    }),
    agentName: (id, signal) => withClient(signal, async (_sdk, _viewer, signal, sdkFor) => {
      const agent = (await agentCatalog(sdkFor, signal)).find(candidate => candidate.agent_id === id);
      return agent ? agent.display_name.trim() || agent.name : null;
    }),
    setup: signal => withClient(signal, async (_sdk, _viewer, signal, sdkFor) =>
      setupCache.read("setup", signal, async shared => {
        const [catalog, definitions, models] = await Promise.all([
          agentCatalog(sdkFor, shared),
          authoringAgents(sdkFor(shared).request),
          listAvailableModelsApiV1ModelsGet(sdkFor(shared).request()).then(({ data }) => data.map(parseModelInfo)),
        ]);
        shared.throwIfAborted();
        const resolved = new Map(definitions.map(agent => [agent.id, agent.resolved_llm_config.model]));
        const agents = catalog.filter(agent => agent.is_available).sort((left, right) =>
          Number(right.name === "MainAgent") - Number(left.name === "MainAgent")).map(agent => {
          const reasoning = agent.runtime_overrides?.reasoning ?? agent.runtime_defaults?.reasoning;
          return {
            id: text(agent.id), name: text(agent.display_name || agent.name),
            model: resolved.get(agent.agent_id) ?? agent.runtime_overrides?.model ?? agent.runtime_defaults?.model,
            reasoning: reasoning?.mode ? { ...reasoning, mode: reasoning.mode } : null,
          };
        });
        return {
          agents, models: models.filter(model => model.available && model.provider_accessible !== false).map(model => ({
            id: model.id, name: model.name || model.id, provider: model.provider || undefined, reasoning: model.supported_reasoning_efforts ?? [], defaultEffort: model.default_reasoning_effort,
            tools: model.capabilities.supports_tools === true, judge: model.capabilities?.supports_json_schema_response_format === true,
          })),
        };
      }),
    ),
    monthlyBudget: signal => withClient(signal, async (sdk, _viewer, signal) =>
      parseMonthlyBudget((await sdk.client.get({ ...sdk.request(), url: root + "/monthly-budget" })).data) as unknown as MonthlyBudget),
    preflight: (input, signal) => withClient(signal, async (sdk, _viewer, signal) => {
      const value = admission((await sdk.client.post({ ...sdk.request(),url:root+"/runs/preflight",headers:{"Content-Type":"application/json"},body:runRequestBody(input) })).data);
      integer(value.candidate_slots); integer(value.judge_slots);
      return value as unknown as Preflight;
    }),
    launch: (input, key, signal) => withClient(signal, async (sdk, _viewer, signal) => {
      return parseRun((await sdk.client.post({ ...sdk.request(),url:root+"/runs",body:runRequestBody(input),headers:{"Content-Type":"application/json","Idempotency-Key":key} })).data);
    }),
    cancel: (id, signal) => withClient(signal, async (sdk, _viewer, signal) => {
      invalidateRun(id);
      try {
        return parseRun((await cancelEvaluationRunApiV1EvalsRunsRunIdCancelPost({...sdk.request(),path:{run_id:validatedId(id)}})).data, id);
      } finally {
        invalidateRun(id);
      }
    }),
    rerun: (run, kind, id, key, signal) => withClient(signal, async (sdk, _viewer, signal) => {
      if (!canRetry(run, kind, id)) throw new Error("This attempt is not available to rerun.");
      invalidateRun(run.id);
      try {
        const request={...sdk.request(),headers:{"Idempotency-Key":key}};
        const run_id=validatedId(run.id), target=validatedId(id);
        const result=kind==="questions"
          ? await rerunEvaluationQuestionApiV1EvalsRunsRunIdQuestionsQuestionIdRerunPost({...request,path:{run_id,question_id:target}})
          : kind==="judge-attempts"
          ? await rerunEvaluationJudgeAttemptApiV1EvalsRunsRunIdJudgeAttemptsJudgeAttemptIdRerunPost({...request,path:{run_id,judge_attempt_id:target}})
          : await rerunEvaluationCandidateAttemptApiV1EvalsRunsRunIdCandidateAttemptsAttemptIdRerunPost({...request,path:{run_id,attempt_id:target}});
        return parseRun(result.data,run.id);
      } finally {
        invalidateRun(run.id);
      }
    }),
    bulkPreflight: (run, kind, input, signal) => withClient(signal, async (sdk, _viewer, signal) => {
      const value = admission((await sdk.client.post({...sdk.request(),url:`${runPath(run.id)}/${kind}/preflight`,headers:{"Content-Type":"application/json"},body:judgeRequestBody(input)})).data);
      integer(value.count);
      if (value.kind !== kind.replace("-", "_")) invalid();
      return value as unknown as BulkPreflight;
    }),
    bulk: (run, kind, input, key, signal) => withClient(signal, async (sdk, _viewer, signal) => {
      if (runActive(run) || run.status === "cancelled") throw new Error("This run is not available to rerun.");
      invalidateRun(run.id);
      try {
        const result = record((await sdk.client.post({...sdk.request(),url:`${runPath(run.id)}/${kind}`,headers:{"Content-Type":"application/json","Idempotency-Key":key},body:judgeRequestBody(input)})).data);
        if (result.run_id !== run.id || result.kind !== kind.replace("-", "_")) invalid();
        return await currentRun(sdk, run, signal);
      } finally {
        invalidateRun(run.id);
      }
    }),
    conversation: (run, id, signal) => withClient(signal, async (sdk, viewer, signal, sdkFor, settings) => {
      requireConversation(run, id);
      const showReasoning = chatShowsReasoning(settings);
      const load = async (activeSdk: EvaluationClient, activeSignal: AbortSignal) => {
        const timeline = parseConversationTimeline((await getConversationTimelineApiV1ConversationsConversationIdTimelineGet({ ...activeSdk.request(), path:{conversation_id:validatedId(id)} })).data);
        activeSignal.throwIfAborted();
        if (timeline.conversation.id !== id) invalid();
        const messages = timeline.messages.map(message => ({
          ...message,
          content: typeof message.content === "string" ? message.content
            : message.content == null ? "" : JSON.stringify(message.content, null, 2),
          ...(!Array.isArray(message.unifiedEvents) && Array.isArray(message.events) && { unifiedEvents: message.events }),
        }));
        const entries = projectSavedConversationTimeline(messages, id, showReasoning);
        return {
          id, title: timeline.conversation.title || "Recorded conversation", entries,
          infoAccess: viewer.admin ? transcriptInfoAccess(timeline, entries) : undefined,
        };
      };
      if (!runActive(run)) return conversationCache.read(JSON.stringify([run.id, id, showReasoning]), signal, shared => load(sdkFor(shared), shared));
      return load(sdk, signal);
    }),
    conversationInfo: (run, id, signal) => withClient(signal, async (sdk, viewer) => {
      if (!viewer.admin) return null;
      requireConversation(run, id);
      try {
        const info = parseConversationDiagnostics((await getConversationInfoViewApiV1ConversationsConversationIdInfoGet({ ...sdk.request(), path:{conversation_id:validatedId(id)} })).data);
        if (info.conversation_id !== id || !/^-?[0-9]+(?:[.][0-9]+)?$/.test(info.total_cost_usd)) invalid();
        return info;
      } catch (error) {
        if (error instanceof AgentFlowError && (error.status_code === 403 || error.status_code === 404)) return null;
        throw error;
      }
    }),
    artifact: (run, conversationId, artifactId, signal) => withClient(signal, async (sdk, _viewer, signal) => {
      requireConversation(run, conversationId);
      const authorizedArtifact = async (activeSdk: EvaluationClient, activeSignal: AbortSignal) => {
        const members = await authoringArtifacts(activeSdk.request,validatedId(conversationId));
        activeSignal.throwIfAborted();
        if (!members.some(item => item.id === artifactId)) throw new Error("This artifact does not belong to the recorded conversation.");
        const artifact = parseArtifact((await getArtifactApiV1ArtifactsArtifactIdGet({ ...activeSdk.request(), path:{artifact_id:validatedId(artifactId)} })).data);
        if (artifact.id !== artifactId || artifact.conversation_id !== null && artifact.conversation_id !== conversationId) invalid();
        return artifact;
      };
      const artifact = await authorizedArtifact(sdk, signal);
      const type = artifact.artifact_type ?? "artifact";
      const spec = type === "report" || nativeChatArtifactTypes.has(type) ? undefined :
        await listArtifactTypesApiV1ArtifactTypesGet(sdk.request()).then(({data}) => data.map(item=>parseArtifactTypeSummary(item)).find(item => item.name === type), () => undefined);
      signal.throwIfAborted();
      return {
        id: artifact.id, type, title: artifactText(artifact.preview?.title) ?? artifactText(artifact.content?.title) ?? "Artifact",
        content: artifact.content, artifactState: artifact.state,
        generating: ["in_progress", "executing", "queued", "running"].includes(String(artifact.state?.stream_status ?? artifact.state?.status ?? "")),
        renderSpec: spec?.render_spec, mdxSource: spec?.mdx_source,
        ...savedChatArtifactReads(artifactId, type, artifact.content, (assetSignal, read) =>
          withClient(assetSignal, async (assetSdk, _viewer, fence) => {
            requireConversation(run, conversationId);
            return read(assetSdk.client, await authorizedArtifact(assetSdk, fence));
          })),
      };
    }),
    improve: (run, id, signal) => withClient(signal, async (sdk, viewer, signal) => {
      if (!viewer.admin || !attempts(run).some(attempt => attempt.id === id && attempt.status === "completed")) throw new Error("This answer is not available to improve.");
      const session = record((await improveEvaluationInLabApiV1EvalsRunsRunIdAttemptsAttemptIdLabPost({...sdk.request(),path:{run_id:validatedId(run.id),attempt_id:validatedId(id)}})).data);
      return text(session.id);
    }),
    adopt: (run, position, name, signal) => withClient(signal, async (sdk, viewer, signal) => {
      if (!viewer.admin || !run.agent_configuration || run.source_evaluation || !attempts(run).some(attempt => attempt.candidate_position === position) || !name.trim()) throw new Error("This setup is not available to adopt.");
      clearSetupCaches();
      const agent = record((await adoptEvaluationConfigurationApiV1EvalsRunsRunIdConfigurationsCandidatePositionAdoptPost({...sdk.request(),path:{run_id:validatedId(run.id),candidate_position:position},body:{name:name.trim()}})).data);
      clearSetupCaches();
      return text(agent.agent_id);
    }),
    validate: (run, position, input, key, signal) => withClient(signal, async (sdk, viewer, signal) => {
      if (!viewer.admin || !run.agent_configuration || run.source_evaluation || !attempts(run).some(attempt => attempt.candidate_position === position) || !input.question_set_ids.length || !validCap(input.max_cost_usd)) throw new Error("Choose validation question sets and enter a cost cap.");
      return parseRun((await validateEvaluationConfigurationApiV1EvalsRunsRunIdConfigurationsCandidatePositionValidatePost({ ...sdk.request(), path:{run_id:validatedId(run.id),candidate_position:position},body:input,headers:{"Idempotency-Key":key} })).data);
    }),
  };
  return repository;
}

export function improvementModel(setup: import("./contracts.ts").SetupOptions, run: Run) {
  const configured = setup.agents.find(agent => agent.id === evalImproverId)?.model;
  const eligible = setup.models.filter(model => model.tools);
  const preferences = [configured, ...attempts(run).map(attempt => attempt.model_id), run.judge.model_id];
  return preferences.find(id => eligible.some(model => model.id === id)) ?? eligible[0]?.id;
}

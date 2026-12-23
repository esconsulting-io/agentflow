import {
  streamChatWithAgentApiV1AgentsAgentIdChatPost, streamRunSubAgentApiV1AgentsAgentIdSubAgentsSubAgentIdRunPost,
  evaluateLabConfigurationsApiV1AgentLabSessionsSessionIdEvaluationsPost,
  generateAgentLabRecommendationsApiV1AgentLabSessionsSessionIdRecommendationsPost,
  approveAgentLabRecommendationApiV1AgentLabSessionsSessionIdRecommendationsProposalsProposalIdApprovePost,
  rejectAgentLabRecommendationApiV1AgentLabSessionsSessionIdRecommendationsProposalsProposalIdRejectPost,
  addAgentLabCandidateApiV1AgentLabSessionsSessionIdCandidatesPost,
  createAgentLabMessageApiV1AgentLabSessionsSessionIdMessagesPost,
  createAgentLabSessionApiV1AgentLabSessionsPost,
  getAgentLabSeedApiV1AgentLabSeedGet,
  promoteAgentLabResponseApiV1AgentLabSessionsSessionIdMessagesMessageIdResponsesCandidateIdPromotePost,
  removeAgentLabCandidateApiV1AgentLabSessionsSessionIdCandidatesCandidateIdDelete,
  replaceAgentLabCandidateApiV1AgentLabSessionsSessionIdCandidatesCandidateIdPatch,
  updateAgentLabMessageResponseApiV1AgentLabSessionsSessionIdMessagesMessageIdResponsesCandidateIdPatch,
  updateConversationPartFeedbackApiV1ConversationsConversationIdPartsPartIdFeedbackPatch,
  getAgentApiV1AgentsAgentIdGet,
  getAgentLabSessionApiV1AgentLabSessionsSessionIdGet,
  getAgentPromptBlocksApiV1AgentsAgentIdPromptBlocksGet,
  getArtifactApiV1ArtifactsArtifactIdGet,
  getConversationApiV1ConversationsConversationIdGet,
  getConversationTimelineApiV1ConversationsConversationIdTimelineGet,
  getConversationTraceViewApiV1ConversationsConversationIdTraceGet,
  getSettingsApiV1SettingsGet,
  listAgentArtifactTypesApiV1AgentsAgentIdArtifactTypesGet,
  listAgentGuardrailsApiV1AgentsAgentIdGuardrailsGet,
  listAgentKnowledgeBasesApiV1AgentsAgentIdKnowledgeBasesGet,
  listAgentLabCandidatesApiV1AgentLabCandidatesGet,
  listAgentLabSessionsApiV1AgentLabSessionsGet,
  listAgentSkillsApiV1AgentsAgentIdSkillsGet,
  listAgentToolsApiV1AgentsAgentIdToolsGet,
  listArtifactTypesApiV1ArtifactTypesGet,
  listAvailableModelsApiV1ModelsGet
} from "@es-agentflow/sdk";
import { authoringArtifacts } from "./core-authoring.ts";
import { scopedCoreSession } from "./scoped-core-session.ts";
import { hasSessionAuthorization } from "./local-session.ts";
import {reasoningChoice} from "./agents/reasoning.ts";
import { parseAgentLabCreateMessageResponse, parseAgentLabSeed, parseAgentLabSession, parseAgentLabUpdateMessageResponse, parseAgentLabCandidateListResponse, parseAgentLabTraceResponse, parseAgentLabPromotedAgent, parseAgentLabTimelineResponse } from "./responses/evaluations.ts";
import { parseAgentDetail } from "./responses/agents.ts";
import { parseAgentGuardrail } from "./responses/guardrails.ts";
import { parseAgentPromptBlocks } from "./responses/prompts.ts";
import { parseAgentToolSummary } from "./responses/tools.ts";
import { parseArtifact, parseArtifactTypeSummary } from "./responses/artifacts.ts";
import { parseConversationMetadata, parseConversationTimeline } from "./responses/conversations.ts";
import { parseKnowledgeBaseSummary } from "./responses/knowledge-bases.ts";
import { parseModelInfo, type ModelInfo, parseRetrievalMode, parseResponseFormat, parseReasoningConfig } from "./responses/models.ts";
import { parseSkill } from "./responses/skills.ts";
import { parseEvent } from "./responses/events.ts";
import type { AgentLabCandidate, AgentLabEffectiveConfig } from "./responses/evaluations.ts";
import type { AgentRuntimeOverrides } from "./responses/agents.ts";
import type { ConversationInfo } from "./responses/conversations.ts";
import { responseIdentity, feedbackValue, savedResponseAssistant, responseTrace, responseTraceDebug } from "./experiment-responses.ts";
import type { ExperimentResponseTarget, ExperimentPromotedAgent } from "./experiment-responses.ts";
import { parseExperimentSession, parseExperimentSessions, validEvaluationCap, validationCandidateIds, validateExperimentEvaluation } from "./experiment-evaluation-wire.ts";
import type { WireExperimentSession, WireExperimentSession as AgentLabSession } from "./experiment-evaluation-wire.ts";
type AgentLabMessageLane=WireExperimentSession["messages"][number]["lanes"][number];
import { executable } from "./agents/create.ts";
import { samplingDraft, samplingUpdate, supportedEfforts } from "./agents/config.ts";
import { instructionsOf } from "./agents/sdk-context.ts";
import { chatObject } from "./chat-configuration.ts";
import { artifactText, nativeChatArtifactTypes } from "./chat-artifact-data.ts";
import { savedChatArtifactReads } from "./sdk-chat-artifact-reads.ts";
import { createExperimentChatStream, savedExperimentChat } from "./experiment-chat.ts";
import { workspaceSession, type WorkspaceSession } from "./core-session.ts";
import { createSwrCache } from "./query-cache.ts";
import { WriteRejectedError, WriteUnconfirmedError, isDefiniteRejection } from "./agents/write-outcome.ts";
import {
  ExperimentUnavailable, canEditExperiment, maxExperimentCandidates, maxExperimentPrompt,
  readEvaluationReference, recordedScope, validExperimentId, validateSetup,
} from "./experiments.ts";
import type { ExperimentCandidate, ExperimentEvaluation, ExperimentResource, ExperimentSession, ExperimentsRepository } from "./experiments.ts";
import { sdkRecordIcon } from './record-icons.ts';
import type { Experiment, Turn } from "./agent-lab.ts";

function assignedResources(result: PromiseSettledResult<readonly {
  id: string; name?: string | null; label?: string | null; display_name?: string | null; description?: string | null;
}[]>): ExperimentResource[] | undefined {
  if (result.status === "rejected") return undefined;
  return result.value.map(row => ({
    id: row.id, name: row.display_name || row.label || row.name || row.id, description: row.description ?? undefined,
  }));
}

function candidateFromSdk(candidate: AgentLabCandidate): ExperimentCandidate {
  return {
    id: candidate.id, agentId: candidate.agent_id, parentId: candidate.parent_agent_id,
    name: candidate.display_name || candidate.name,
    ...sdkRecordIcon(candidate),
    available: candidate.is_available === true && validExperimentId(candidate.agent_id) &&
      (candidate.kind === "agent" || validExperimentId(candidate.parent_agent_id)),
    runtimeDefaults: candidate.runtime_defaults, overrides: candidate.runtime_overrides,
  };
}

function experimentSummary(session: AgentLabSession): Experiment {
  return {
    id: session.id, title: session.title,
    type: readEvaluationReference(session.evaluation_source) ? "Evaluation experiment" : "Comparison",
    candidates: session.candidates.map(candidate => candidate.display_name || candidate.name),
    updated: session.updated_at.toISOString(), turns: [],
  };
}

function sessionProjection(
  session: WireExperimentSession, info: ConversationInfo, laneInfo: ReadonlyMap<string, ConversationInfo>,
  timelines = new Map<string, Record<string, unknown>[]>(), evaluationAdmin = false, showReasoning = false,
): ExperimentSession {
  const slots = session.candidates.map(candidateFromSdk);
  const access = info.access_level === "owner" || info.access_level === "editor" || info.access_level === "viewer"
    ? info.access_level : "unknown";
  const evaluation = readEvaluationReference(session.evaluation_source);
  const canPrepareEvaluation = Boolean(evaluation?.attempt && !session.read_only &&
    (access === "owner" || access === "editor") && evaluationAdmin &&
    scopeAllowsTenantExecution(info.creation_scope) && slots.every(slot => slot.available));
  const evaluationRuns = Array.isArray(session.evaluation_runs)
    ? session.evaluation_runs.map(readEvaluationReference).filter((value): value is ExperimentEvaluation => Boolean(value)) : [];
  return {
    ...experimentSummary(session), slots, access,
    readOnly: session.read_only || slots.some(candidate => !candidate.available),
    canChangeSlots: !session.messages_has_more && session.messages.length <= (session.source_seed ? 1 : 0),
    ...(session.source_seed ? { sourceSeed: session.source_seed } : {}),
    ...(evaluation ? { evaluation, canPrepareEvaluation, validationCandidateIds: canPrepareEvaluation ? validationCandidateIds(session) : [] } : {}),
    evaluationRuns,
    auto: session.auto, moreTurns: session.messages_has_more,
    turns: session.messages.map(message => ({
      id: message.id, prompt: message.prompt,
      lanes: message.lanes.map(lane => {
        const metadata = laneInfo.get(lane.conversation_id);
        const current = slots.find(candidate =>
          candidate.id === lane.candidate_id && session.lanes.some(item =>
            item.candidate_id === candidate.id && item.conversation_id === lane.conversation_id));
        const messages = timelines.get(lane.conversation_id);
        const assistant = !lane.observed && messages ? savedResponseAssistant(messages, lane.message_id) : undefined;
        const content = typeof assistant?.content === "string" ? assistant.content : lane.content;
        const laneEditable = metadata && (metadata.access_level === "owner" || metadata.access_level === "editor") &&
          scopeAllowsTenantExecution(metadata.creation_scope);
        const feedback = feedbackValue(assistant?.feedback);
        const feedbackPartId = assistant?.feedback_enabled === true && validExperimentId(assistant.feedback_part_id)
          ? assistant.feedback_part_id : undefined;
        const experimentSeed = evaluationAdmin && current?.available && lane.status === "completed" &&
          assistant?.request_user_part_id === lane.message_id && validExperimentId(assistant.id) &&
          metadata?.agent_id === current.agentId && scopeAllowsTenantExecution(metadata.creation_scope) && content.trim()
          ? { source_conversation_id: lane.conversation_id, source_assistant_part_id: assistant.id,
            source_user_part_id: lane.message_id, source_agent_id: current.agentId }
          : undefined;
        return {
          observed: lane.observed,
          slotId: lane.candidate_id, conversationId: lane.conversation_id, messageId: lane.message_id,
          name: current?.name ?? metadata?.title ?? "Historical run", content,
          ...(assistant && savedExperimentChat(assistant, lane.conversation_id, content, lane.status, showReasoning)),
          feedback: feedback === "thumbs_up" ? "Positive" : feedback === "thumbs_down" ? "Negative" : "None",
          feedbackPartId, feedbackAvailable: Boolean(laneEditable && current?.available && feedbackPartId && lane.status === "completed"),
          traceAvailable: Array.isArray(assistant?.unifiedEvents) && assistant.unifiedEvents.length > 0,
          promotionAvailable: Boolean(laneEditable && current?.available && !lane.observed && lane.status === "completed"),
          experimentSeed,
          scope: metadata ? recordedScope(metadata.creation_scope) : "Scope not recorded",
          ...(lane.status ? { status: lane.status } : {}),
          ...(["failed", "failed_partial", "cancelled", "cancelled_partial"].includes(lane.status ?? "")
            ? { error: lane.status?.startsWith("cancelled") ? "Run cancelled." : "Run failed." } : {}),
          ...(lane.recommended ? { recommendation: lane.recommended_reason || "Recommended response" } : {}),
        };
      }),
    })),
  };
}

// A later answer in the same conversation must never be matched to an earlier request.
export function savedLaneText(messages: readonly Record<string, unknown>[], messageId: string) {
  const content = savedResponseAssistant(messages, messageId)?.content;
  return typeof content === "string" ? content : undefined;
}

function scopeAllowsTenantExecution(scope: ConversationInfo["creation_scope"]) {
  return scope.status !== "partition_only" &&
    (scope.status !== "recorded" || scope.path.every(segment => segment.scope_type === "tenant"));
}

// Settings may use shared tenant ownership. Only call this after Core accepted the same frozen bearer.
function acceptedBearerSubject(headers: Headers): string | null {
  try {
    const encoded = headers.get("authorization")?.match(/^Bearer (\S+)$/i)?.[1].split(".")[1];
    if (!encoded) return null;
    const base64 = encoded.replaceAll("-", "+").replaceAll("_", "/");
    const bytes = Uint8Array.from(atob(base64.padEnd(Math.ceil(base64.length / 4) * 4, "=")), character => character.charCodeAt(0));
    const claims = JSON.parse(new TextDecoder().decode(bytes));
    return typeof claims.iss === "string" && claims.iss.startsWith("https://") &&
      typeof claims.sub === "string" && claims.sub && claims.sub === claims.sub.trim() &&
      !claims.sub.endsWith("@clients") && claims.gty !== "client-credentials"
      ? JSON.stringify([claims.iss, claims.sub]) : null;
  } catch { return null; }
}

/** Runtime values come from this saved lane. Identity and transport options are supplied separately. */
function laneOptions(lane: AgentLabMessageLane, candidate: AgentLabCandidate) {
  const effective = lane.effective_config as AgentLabEffectiveConfig | null;
  const runtime: AgentRuntimeOverrides = {
    ...candidate.runtime_defaults, ...lane.runtime_overrides, ...effective?.runtime_overrides,
  };
  for (const [key, values, limit, unique] of [
    ["selected_tools", effective?.selected_tools, 1000, true],
    ["prompt_block_removals", effective?.prompt_block_removals, 50, true],
    ["skills", effective?.skills, 50, false],
    ["artifacts", effective?.artifacts, 50, false],
  ] as const) {
    if (values == null) continue;
    if (!Array.isArray(values) || values.length > limit || values.some(value => typeof value !== "string" || !value || value !== value.trim() || value.length > 255) ||
      (unique && new Set(values).size !== values.length)) throw new Error(`Invalid ${key} in saved lane configuration.`);
  }
  const fields = {
    origin_type: "agent_lab", automated: false, verbose: true,
    model: runtime.model, temperature: runtime.temperature, max_tokens: runtime.max_tokens,
    top_p: runtime.top_p, frequency_penalty: runtime.frequency_penalty, presence_penalty: runtime.presence_penalty,
    reasoning: runtime.reasoning == null ? undefined : parseReasoningConfig(runtime.reasoning), include_reasoning: runtime.include_reasoning, reasoning_summary: runtime.reasoning_summary,
    response_format: runtime.response_format == null ? undefined : parseResponseFormat(runtime.response_format),
    retrieval_mode: runtime.retrieval_mode == null ? undefined : parseRetrievalMode(runtime.retrieval_mode),
    selected_tools: effective?.selected_tools, skills: effective?.skills, artifacts: effective?.artifacts,
    prompt_blocks: effective?.prompt_blocks, prompt_block_removals: effective?.prompt_block_removals,
  };
  return Object.fromEntries(Object.entries(fields).filter(([, value]) => value != null));
}

export function createSdkExperimentsRepository(
  base: WorkspaceSession, nested: boolean, expectedTenant?: string, fetcher: typeof fetch = fetch, evaluationAdmin = false,
): ExperimentsRepository {
  const lifetime = new AbortController();
  const executionUnavailable = nested ? "New experiments and runs are available from the tenant workspace." : null;
  const signalFor = (signal: AbortSignal) => AbortSignal.any([lifetime.signal, signal]);
  const tenant = new Headers(base.transport.extra_headers).get("x-agentflow-tenant") ?? expectedTenant ?? null;
  let identity: string | null = null;
  const candidatesCache = createSwrCache<ExperimentCandidate[]>({ ttlMs: 30_000, maxEntries: 2 });
  const modelsCache = createSwrCache<ModelInfo[]>({ ttlMs: 60_000, maxEntries: 2 });
  const candidateDetailsCache = createSwrCache<Awaited<ReturnType<NonNullable<ExperimentsRepository["getCandidateDetails"]>>>>({ ttlMs: 30_000, maxEntries: 30 });
  function labClient(fixed:WorkspaceSession,signal:AbortSignal){
    return {request:scopedCoreSession(fixed,null,fetcher)(signal)};
  }
  type LabClient=ReturnType<typeof labClient>;
  const sdkBuilders = new WeakMap<LabClient, (activeSignal: AbortSignal) => LabClient>();
  function clearCaches() {
    candidatesCache.clear();
    modelsCache.clear();
    candidateDetailsCache.clear();
  }
  function bindCaches(owner: string) {
    candidatesCache.setOwner(owner);
    modelsCache.setOwner(owner);
    candidateDetailsCache.setOwner(owner);
  }
  function retire() {
    clearCaches();
    lifetime.abort();
  }
  const reasoningClients = new WeakMap<LabClient, boolean>();
  const promotions = new Map<string, ExperimentPromotedAgent | null>();
  const promotionKey = (id: string, target: ExperimentResponseTarget) => JSON.stringify([id, responseIdentity(target)]);
  async function client(signal: AbortSignal) {
    signal.throwIfAborted();
    const headers = await base.auth.headers();
    signal.throwIfAborted();
    if (!hasSessionAuthorization(base, new Headers(headers))) {
      throw new Error("Couldn’t verify experiment access.");
    }
    const fixed = workspaceSession(base.endpoint, {
        headers: async () => ({ ...headers }),
        refresh: async () => { throw new Error("Experiment access expired. Try again."); },
    }, base.transport.extra_headers, base.transport.timeout);
    const sdk=labClient(fixed,signal);
    const facts: unknown = await getSettingsApiV1SettingsGet({ ...sdk.request() }).then(({data})=>data);
    signal.throwIfAborted();
    const subject = typeof facts === "object" && facts !== null && "user_id" in facts ?
      typeof facts.user_id === "string" && facts.user_id ? facts.user_id :
        facts.user_id === null ? acceptedBearerSubject(new Headers(headers)) : null
      : null;
    if (typeof facts !== "object" || facts === null || !("tenant_name" in facts) ||
        typeof facts.tenant_name !== "string" || !facts.tenant_name || !subject ||
        tenant !== null && facts.tenant_name !== tenant) {
      retire();
      throw new Error("Couldn’t verify experiment access for this tenant.");
    }
    const key = JSON.stringify([facts.tenant_name, subject]);
    if (identity !== null && identity !== key) {
      retire();
      throw new Error("Experiment access changed. Reopen the workspace to continue.");
    }
    identity = key;
    bindCaches(key);
    sdkBuilders.set(sdk, activeSignal => labClient(fixed,signalFor(activeSignal)));
    const general = chatObject(chatObject(chatObject(facts)?.settings)?.general);
    reasoningClients.set(sdk, [general?.showReasoning, general?.show_reasoning].every(value => value === undefined || value === true));
    return sdk;
  }
  function requireTenantExecution() {
    if (executionUnavailable) throw new WriteRejectedError(executionUnavailable);
  }
  function requireId(id: string) {
    if (!validExperimentId(id)) throw new ExperimentUnavailable("Experiment unavailable.");
  }
  function conversationInfo(sdk:LabClient,id:string) {
    return getConversationApiV1ConversationsConversationIdGet({ ...sdk.request(), path:{conversation_id:id} }).then(({data})=>parseConversationMetadata(data));
  }
  function listModels(sdk:LabClient){
    return listAvailableModelsApiV1ModelsGet({ ...sdk.request() }).then(({data})=>data.map(row=>parseModelInfo(row)));
  }
  async function readSession(sdk: LabClient, id: string, signal: AbortSignal) {
    requireId(id);
    try {
      const [raw, info] = await Promise.all([
        getAgentLabSessionApiV1AgentLabSessionsSessionIdGet({ ...sdk.request(), path:{session_id:id} }).then(({data})=>data), conversationInfo(sdk,id),
      ]);
      const session = parseExperimentSession(raw);
      signal.throwIfAborted();
      if (session.id !== id || info.id !== id || info.origin_type !== "agent_lab") throw new ExperimentUnavailable();
      return { session, info };
    } catch (error) {
      const status = (error as { status_code?: number } | null)?.status_code;
      if (status === 403 || status === 404) throw new ExperimentUnavailable();
      throw error;
    }
  }
  async function readLaneTimeline(sdk: LabClient, id: string, signal: AbortSignal) {
    const timeline = await getConversationTimelineApiV1ConversationsConversationIdTimelineGet({ ...sdk.request(), path:{conversation_id:id},query:{scope:"visible"} }).then(({data})=>parseConversationTimeline(data));
    signal.throwIfAborted();
    if (timeline.conversation.id !== id || timeline.conversation.origin_type !== "agent_lab") throw new ExperimentUnavailable();
    return timeline;
  }
  async function detail(sdk: LabClient, id: string, signal: AbortSignal): Promise<ExperimentSession> {
    const { session, info } = await readSession(sdk, id, signal);
    const laneIds = [...new Set(session.messages.flatMap(message => message.lanes.map(lane => lane.conversation_id)))];
    const metadata = new Map<string, ConversationInfo>();
    const timelines = new Map<string, Record<string, unknown>[]>();
    const hydrate = new Set(session.messages.flatMap(message => message.lanes)
      .filter(lane => !lane.observed && lane.status !== "idle" && lane.status !== "dispatch_pending")
      .map(lane => lane.conversation_id));
    // Use the same visible access policy for recorded lanes, including removed/replaced slots.
    for (let start = 0; start < laneIds.length; start += 8) {
      await Promise.all(laneIds.slice(start, start + 8).filter(validExperimentId).map(async laneId => {
        try {
          const [lane, timeline] = await Promise.all([
            conversationInfo(sdk,laneId),
            hydrate.has(laneId) ? readLaneTimeline(sdk, laneId, signal).catch(() => null) : Promise.resolve(null),
          ]);
          if (lane.id !== laneId || lane.origin_type !== "agent_lab") return;
          metadata.set(laneId, lane);
          if (timeline) timelines.set(laneId, timeline.messages);
        } catch {
          signal.throwIfAborted();
        }
      }));
    }
    signal.throwIfAborted();
    return sessionProjection(session, info, metadata, timelines, evaluationAdmin && !nested, reasoningClients.get(sdk));
  }
  async function editable(sdk: LabClient, id: string, signal: AbortSignal) {
    requireTenantExecution();
    const { session, info } = await readSession(sdk, id, signal);
    const view = sessionProjection(session, info, new Map());
    if (!canEditExperiment(view) || view.evaluation) throw new WriteRejectedError("This experiment is read only.");
    requireExecutionScope(info);
    return { session, view };
  }
  async function write<T>(request: () => Promise<T>): Promise<T> {
    try { return await request(); }
    catch (error) {
      if (isDefiniteRejection(error)) throw new WriteRejectedError("The server declined the change. Check access and the current experiment.", { cause: error });
      throw new WriteUnconfirmedError("The change could not be confirmed. Check saved state before retrying.", { cause: error });
    }
  }
  async function confirm(sdk: LabClient, id: string, signal: AbortSignal) {
    try { return await detail(sdk, id, signal); }
    catch (error) { throw new WriteUnconfirmedError("The change was accepted. Check saved state to recover it.", { cause: error }); }
  }
  async function listCandidates(sdk: LabClient, signal: AbortSignal, force = false) {
    const build = sdkBuilders.get(sdk);
    return candidatesCache.read("candidates", signal, async shared => {
      const result = await listAgentLabCandidatesApiV1AgentLabCandidatesGet({ ...(build ? build(shared) : sdk).request() }).then(({data})=>parseAgentLabCandidateListResponse(data));
      shared.throwIfAborted();
      return result.candidates.map(candidateFromSdk);
    }, { force });
  }
  function requireExecutionScope(info: ConversationInfo) {
    const scope = info.creation_scope;
    if (!scopeAllowsTenantExecution(scope)) {
      throw new WriteRejectedError("The recorded run scope is unavailable for new execution.");
    }
  }
  async function runTarget(sdk: LabClient, session: AgentLabSession, slotId: string, conversationId: string) {
    const candidate = session.candidates.find(item => item.id === slotId);
    if (!candidate || !validExperimentId(conversationId) ||
        !session.lanes.some(item => item.candidate_id === slotId && item.conversation_id === conversationId)) {
      throw new WriteRejectedError("The saved run slot could not be verified.");
    }
    const conversation = await conversationInfo(sdk,conversationId);
    if (conversation.id !== conversationId || conversation.agent_id !== candidate.agent_id ||
        conversation.origin_type !== "agent_lab" ||
        (conversation.access_level !== "owner" && conversation.access_level !== "editor")) {
      throw new WriteRejectedError("The run conversation is unavailable.");
    }
    requireExecutionScope(conversation);
    return { candidate, conversation };
  }
  async function dispatch(
    sdk: LabClient, target: Awaited<ReturnType<typeof runTarget>>, lane: AgentLabMessageLane, text: string,
    signal: AbortSignal, progress?: (view: Pick<Turn["lanes"][number], "content" | "chat" | "reasoning">) => void,
  ) {
    const { candidate, conversation } = target;
    const payload = laneOptions(lane, candidate);
    const body={...payload,message:text,conversation_id:conversation.id,message_id:lane.message_id,stream:true as const};
    const controller=new AbortController();
    const request=sdk.request();
    const options={...request,body,signal:AbortSignal.any([signal,controller.signal,request.signal]),sseMaxRetryAttempts:1};
    const events=candidate.kind==="sub_agent"&&candidate.parent_agent_id
      ? streamRunSubAgentApiV1AgentsAgentIdSubAgentsSubAgentIdRunPost({...options,path:{agent_id:candidate.parent_agent_id,sub_agent_id:candidate.agent_id}})
      : streamChatWithAgentApiV1AgentsAgentIdChatPost({...options,path:{agent_id:candidate.agent_id}});
    const stream = createExperimentChatStream(conversation.id, lane.message_id, reasoningClients.get(sdk) === true);
    let timer: ReturnType<typeof setTimeout> | undefined;
    function publish() {
      clearTimeout(timer);
      timer = undefined;
      if (!signal.aborted) progress?.(stream.snapshot());
    }
    try {
      for await (const event of events) {
        signal.throwIfAborted();
        if (progress && stream.accept(parseEvent(event))) timer ??= setTimeout(publish, 32);
      }
    } finally {
      controller.abort();
      if (timer !== undefined) publish();
    }
  }
  function laneHasReceipt(view: ExperimentSession, turnId: string, messageId: string) {
    return view.turns.find(turn => turn.id === turnId)?.lanes.some(lane => lane.messageId === messageId &&
      lane.status && !["idle", "dispatch_pending"].includes(lane.status));
  }
  async function responseContext(sdk: LabClient, id: string, target: ExperimentResponseTarget, signal: AbortSignal) {
    if (!Object.values(target).every(validExperimentId)) throw new ExperimentUnavailable();
    const { session, info } = await readSession(sdk, id, signal);
    const lane = session.messages.find(turn => turn.id === target.turnId)?.lanes.find(item =>
      item.candidate_id === target.slotId && item.conversation_id === target.conversationId && item.message_id === target.messageId);
    if (!lane || lane.observed) throw new ExperimentUnavailable("This saved response changed.");
    const laneInfo = await conversationInfo(sdk,lane.conversation_id);
    signal.throwIfAborted();
    if (laneInfo.id !== lane.conversation_id || laneInfo.origin_type !== "agent_lab") throw new ExperimentUnavailable();
    return { session, info, lane, laneInfo };
  }
  async function readResponse(sdk: LabClient, lane: AgentLabMessageLane, signal: AbortSignal) {
    const timeline = await readLaneTimeline(sdk, lane.conversation_id, signal);
    return { timeline, assistant: savedResponseAssistant(timeline.messages, lane.message_id) };
  }
  async function readTraceResponse(sdk: LabClient, lane: AgentLabMessageLane, signal: AbortSignal) {
    const { timeline, assistant } = await readResponse(sdk, lane, signal);
    if (!assistant) return undefined;
    return parseAgentLabTimelineResponse({
      conversation: timeline.conversation,
      messages: [{ type: assistant.type, id: assistant.id, role: assistant.role, seq: assistant.seq,
        metadata: { root_call_id: chatObject(assistant.metadata)?.root_call_id }, unifiedEvents: assistant.unifiedEvents }],
    }).messages[0];
  }
  function assertResponseWritable(context: Awaited<ReturnType<typeof responseContext>>) {
    requireTenantExecution();
    const { session, info, lane, laneInfo } = context;
    const view = sessionProjection(session, info, new Map());
    const slot = view.slots.find(slot => slot.id === lane.candidate_id);
    if (!canEditExperiment(view) || view.evaluation || !slot?.available ||
        laneInfo.agent_id !== slot.agentId || !["owner", "editor"].includes(laneInfo.access_level ?? "") ||
        lane.status !== "completed" ||
        !session.lanes.some(item => item.candidate_id === lane.candidate_id && item.conversation_id === lane.conversation_id)) {
      throw new WriteRejectedError("This saved response is read only.");
    }
    requireExecutionScope(info);
    requireExecutionScope(laneInfo);
    return slot;
  }
  async function confirmPromotion(sdk: LabClient, promotion: ExperimentPromotedAgent, signal: AbortSignal) {
    candidatesCache.clear();
    try {
      const candidates = await listCandidates(sdk, signal, true);
      if (!candidates.some(item => item.agentId === promotion.id && item.parentId === promotion.parentId)) throw new Error();
      return promotion;
    } catch (cause) {
      throw new WriteUnconfirmedError("The agent was created. Check the agent catalog to verify it.", { cause });
    }
  }
  return {
    mode: "live", executionUnavailable, retire,
    async listExperiments(signal) {
      signal = signalFor(signal);
      const sdk = await client(signal), results = new Map<string, Experiment>();
      let offset = 0;
      while (true) {
        const page = parseExperimentSessions(await listAgentLabSessionsApiV1AgentLabSessionsGet({ ...sdk.request(), query:{limit:50,offset} }).then(({data})=>data));
        signal.throwIfAborted();
        if (page.offset !== offset || offset > 0 && page.sessions.length && page.sessions.every(session => results.has(session.id))) {
          throw new Error("Experiment pagination changed. Try again.");
        }
        for (const session of page.sessions) if (validExperimentId(session.id)) results.set(session.id, experimentSummary(session));
        offset += page.sessions.length;
        if (!page.sessions.length || offset >= page.total) return [...results.values()];
      }
    },
    async getExperiment(id, signal) {
      signal = signalFor(signal);
      requireId(id);
      return detail(await client(signal), id, signal);
    },
    async listCandidates(signal) {
      signal = signalFor(signal);
      return listCandidates(await client(signal), signal);
    },
    async listModels(signal) {
      signal = signalFor(signal);
      const sdk = await client(signal);
      const build = sdkBuilders.get(sdk);
      return modelsCache.read("models", signal, async shared => {
        const results = await listModels(build ? build(shared) : sdk);
        shared.throwIfAborted();
        return results;
      });
    },
    async getCandidateDetails(id, slotId, signal) {
      requireTenantExecution();
      signal = signalFor(signal);
      const sdk = await client(signal);
      const build = sdkBuilders.get(sdk);
      const { session } = await readSession(sdk, id, signal);
      const slot = session.candidates.find(candidate => candidate.id === slotId);
      if (!slot || !candidateFromSdk(slot).available) throw new ExperimentUnavailable();
      return candidateDetailsCache.read(slot.agent_id, signal, async shared => {
        const activeSdk = build ? build(shared) : sdk;
        const assigned = { include_unavailable: true };
        const [config, tools, bases, skills, artifacts, guardrails, prompt] = await Promise.allSettled([
          getAgentApiV1AgentsAgentIdGet({ ...activeSdk.request(), path:{agent_id:slot.agent_id} }).then(({data})=>parseAgentDetail(data)),
          listAgentToolsApiV1AgentsAgentIdToolsGet({ ...activeSdk.request(), path:{agent_id:slot.agent_id},query:assigned }).then(({data})=>data.map(row=>parseAgentToolSummary(row))), listAgentKnowledgeBasesApiV1AgentsAgentIdKnowledgeBasesGet({ ...activeSdk.request(), path:{agent_id:slot.agent_id},query:assigned }).then(({data})=>data.map(row=>parseKnowledgeBaseSummary(row))),
          listAgentSkillsApiV1AgentsAgentIdSkillsGet({ ...activeSdk.request(), path:{agent_id:slot.agent_id},query:assigned }).then(({data})=>data.map(row=>parseSkill(row))), listAgentArtifactTypesApiV1AgentsAgentIdArtifactTypesGet({ ...activeSdk.request(), path:{agent_id:slot.agent_id},query:assigned }).then(({data})=>data.map(row=>parseArtifactTypeSummary(row))), listAgentGuardrailsApiV1AgentsAgentIdGuardrailsGet({ ...activeSdk.request(), path:{agent_id:slot.agent_id},query:assigned }).then(({data})=>data.map(row=>parseAgentGuardrail(row))),
          getAgentPromptBlocksApiV1AgentsAgentIdPromptBlocksGet({ ...activeSdk.request(), path:{agent_id:slot.agent_id} }).then(({data})=>parseAgentPromptBlocks(data)),
        ]);
        const agent = config.status === "fulfilled" && config.value.id === slot.agent_id ? config.value : null;
        const reasoning = agent?.resolved_llm_config.reasoning ?? agent?.llm_config.reasoning;
        shared.throwIfAborted();
        return {
          description: agent?.description ?? "",
          runtime: agent ? { ...agent.resolved_llm_config, reasoning: reasoning == null ? null : parseReasoningConfig(reasoning) } : null,
          instructions: prompt.status === "fulfilled" ? instructionsOf(prompt.value, prompt.value).text : null,
          resources: {
            tools: assignedResources(tools), knowledge: assignedResources(bases), skills: assignedResources(skills),
            artifacts: assignedResources(artifacts), guardrails: assignedResources(guardrails),
          },
        };
      });
    },
    async createExperiment(setup, signal) {
      requireTenantExecution();
      signal = signalFor(signal);
      const sdk = await client(signal);
      const title = validateSetup(setup, await listCandidates(sdk, signal, true));
      if (setup.seed && !setup.candidateIds.includes(setup.seed.source_agent_id)) {
        throw new WriteRejectedError("The original agent is required for this seeded experiment.");
      }
      const session = await write(() => createAgentLabSessionApiV1AgentLabSessionsPost({...sdk.request(),body:{...(title ? {title} : {}),candidate_ids:setup.candidateIds,...(setup.seed ? {seed:setup.seed} : {})}}).then(({data})=>parseAgentLabSession(data)));
      try { return await confirm(sdk, session.id, signal); }
      catch (error) { throw new WriteUnconfirmedError("Check the saved experiment.", { observed: session.id, cause: error }); }
    },
    async getSeed(seed, signal) {
      requireTenantExecution();
      signal = signalFor(signal);
      const sdk=await client(signal);
      const result=await getAgentLabSeedApiV1AgentLabSeedGet({...sdk.request(),query:seed}).then(({data})=>parseAgentLabSeed(data));
      signal.throwIfAborted();
      if (Object.entries(seed).some(([key, id]) => result[key] !== id)) throw new ExperimentUnavailable();
      return { prompt: result.prompt, response: result.response };
    },
    async updateSlot(id, change, signal) {
      signal = signalFor(signal);
      const sdk = await client(signal);
      const { view } = await editable(sdk, id, signal);
      if (change.action !== "configure" && !view.canChangeSlots) throw new WriteRejectedError("Run slots lock after the first prompt.");
      if ("slotId" in change) {
        const index = view.slots.findIndex(slot => slot.id === change.slotId);
        if (index < 0 || (index === 0 && change.action !== "configure")) throw new WriteRejectedError("The baseline run stays pinned.");
      }
      if (change.action === "add" && view.slots.length >= maxExperimentCandidates) throw new WriteRejectedError("Choose up to three runs.");
      if ("candidateId" in change && !(await listCandidates(sdk, signal, true)).some(candidate => candidate.id === change.candidateId && candidate.available)) {
        throw new WriteRejectedError("This candidate is unavailable for new runs.");
      }
      if (change.action === "configure" && change.overrides) {
        const slot = view.slots.find(candidate => candidate.id === change.slotId)!;
        const old = slot.overrides ?? {};
        const overrides = change.overrides;
        let modelId = overrides.model ?? slot.runtimeDefaults?.model;
        if (!modelId && overrides.reasoning?.mode === "effort") {
          const agent = await getAgentApiV1AgentsAgentIdGet({ ...sdk.request(), path:{agent_id:slot.agentId} }).then(({data})=>parseAgentDetail(data));
          signal.throwIfAborted();
          if (agent.id === slot.agentId) modelId = agent.resolved_llm_config.model;
        }
        if (overrides.model !== old.model || reasoningChoice(overrides.reasoning) !== reasoningChoice(old.reasoning) || modelId) {
          const models = await listModels(sdk);
          const model = models.find(item => item.id === modelId);
          signal.throwIfAborted();
          if (overrides.model && (!model || !executable(model))) throw new WriteRejectedError("Choose an available model.");
          if (overrides.reasoning?.mode === "effort" && !supportedEfforts(model).includes(overrides.reasoning.effort!)) {
            throw new WriteRejectedError("Choose a reasoning effort supported by the model.");
          }
          samplingUpdate(samplingDraft(overrides), samplingDraft(old), model);
        } else {
          samplingUpdate(samplingDraft(overrides), samplingDraft(old));
        }
      }
      await write(() => {
        switch (change.action) {
          case "add": return addAgentLabCandidateApiV1AgentLabSessionsSessionIdCandidatesPost({...sdk.request(),path:{session_id:id},body:{candidate_id:change.candidateId}}).then(({data})=>parseAgentLabSession(data));
          case "replace": return replaceAgentLabCandidateApiV1AgentLabSessionsSessionIdCandidatesCandidateIdPatch({...sdk.request(),path:{session_id:id,candidate_id:change.slotId},body:{candidate_id:change.candidateId}}).then(({data})=>parseAgentLabSession(data));
          case "remove": return removeAgentLabCandidateApiV1AgentLabSessionsSessionIdCandidatesCandidateIdDelete({...sdk.request(),path:{session_id:id,candidate_id:change.slotId}}).then(({data})=>parseAgentLabSession(data));
          case "configure": {
            const request=sdk.request();
            return request.client.patch({...request,url:"/api/v1/agent-lab/sessions/{session_id}/candidates/{candidate_id}/overrides",
              path:{session_id:id,candidate_id:change.slotId},headers:{"Content-Type":"application/json"},
              body:{runtime_overrides:change.overrides}}).then(({data})=>parseAgentLabSession(data));
          }
        }
      });
      return confirm(sdk, id, signal);
    },
    async sendPrompt(id, prompt, signal, publish) {
      signal = signalFor(signal);
      const sdk = await client(signal);
      const { session } = await editable(sdk, id, signal);
      const text = prompt.trim();
      if (!text || [...text].length > maxExperimentPrompt) throw new WriteRejectedError("Enter a prompt of 20,000 characters or fewer.");
      if (!session.lanes.length || session.lanes.length > maxExperimentCandidates || session.lanes.length !== session.candidates.length ||
          new Set(session.lanes.map(lane => lane.candidate_id)).size !== session.lanes.length ||
          new Set(session.lanes.map(lane => lane.conversation_id)).size !== session.lanes.length) {
        throw new WriteRejectedError("The saved run slots could not be verified.");
      }
      const targets = new Map(await Promise.all(session.lanes.map(async lane =>
        [lane.candidate_id, await runTarget(sdk, session, lane.candidate_id, lane.conversation_id)] as const)));
      signal.throwIfAborted();
      const receipt = await write(() => createAgentLabMessageApiV1AgentLabSessionsSessionIdMessagesPost({...sdk.request(),path:{session_id:id},body:{message:text}}).then(({data})=>parseAgentLabCreateMessageResponse(data)));
      const message = {...receipt.message, lanes:receipt.message.responses.map(response=>({...response,conversation_id:targets.get(response.candidate_id)?.conversation.id??""}))};
      if (!validExperimentId(message.id) || message.prompt !== text || message.lanes.length !== targets.size ||
          new Set(message.lanes.map(lane => lane.candidate_id)).size !== targets.size ||
          message.lanes.some(lane => targets.get(lane.candidate_id)?.conversation.id !== lane.conversation_id || !validExperimentId(lane.message_id))) {
        throw new WriteUnconfirmedError("The prompt was saved but its run slots could not be verified.");
      }
      signal.throwIfAborted();
      const active: Turn = { id: message.id, prompt: text, lanes: message.lanes.map(lane => ({
        slotId: lane.candidate_id, messageId: lane.message_id, conversationId: lane.conversation_id,
        name: targets.get(lane.candidate_id)!.candidate.display_name, content: "", status: "running", feedback: "None",
      })) };
      const cloneActive = (): Turn => ({ ...active, lanes: active.lanes.map(lane => ({ ...lane })) });
      let publishTimer: ReturnType<typeof setTimeout> | undefined;
      let publishDirty = false;
      const flushPublish = () => {
        clearTimeout(publishTimer);
        publishTimer = undefined;
        if (!publishDirty || signal.aborted) return;
        publishDirty = false;
        publish?.(cloneActive());
      };
      publish?.(cloneActive());
      try {
        await Promise.allSettled(message.lanes.map((lane, index) => dispatch(
          sdk, targets.get(lane.candidate_id)!, lane, text, signal, view => {
            Object.assign(active.lanes[index], view);
            if (!publish) return;
            publishDirty = true;
            publishTimer ??= setTimeout(flushPublish, 32);
          },
        )));
        flushPublish();
      } finally {
        clearTimeout(publishTimer);
        publishTimer = undefined;
      }
      const saved = await confirm(sdk, id, signal);
      if (message.lanes.some(lane => !laneHasReceipt(saved, message.id, lane.message_id))) {
        throw new WriteUnconfirmedError("The prompt was saved. Check saved state for its run outcomes.", { observed: saved });
      }
      return saved;
    },
    async retryLane(id, turnId, slotId, signal) {
      signal = signalFor(signal);
      const sdk = await client(signal);
      const { session } = await editable(sdk, id, signal);
      const turn = session.messages.find(message => message.id === turnId);
      const lane = turn?.lanes.find(item => item.candidate_id === slotId);
      if (!turn || !lane || lane.observed || !lane.status ||
          !["idle", "dispatch_pending", "failed", "failed_partial", "cancelled", "cancelled_partial"].includes(lane.status)) {
        throw new WriteRejectedError("This run is no longer available to retry.");
      }
      const target = await runTarget(sdk, session, slotId, lane.conversation_id);
      let messageId = lane.message_id;
      if (!["idle", "dispatch_pending"].includes(lane.status)) {
        messageId = `labretry_${crypto.randomUUID()}`;
        const updated = await write(() => updateAgentLabMessageResponseApiV1AgentLabSessionsSessionIdMessagesMessageIdResponsesCandidateIdPatch({...sdk.request(),path:{session_id:id,message_id:turnId,candidate_id:slotId},body:{message_id:messageId,recommended:false}}).then(({data})=>parseAgentLabUpdateMessageResponse(data)));
        if (updated.response.message_id !== messageId || updated.response.candidate_id !== slotId) throw new WriteUnconfirmedError("The new run identity could not be verified.");
      }
      const pendingSourceVariant = session.source_seed && session.messages[0]?.id === turnId &&
        ["idle", "dispatch_pending"].includes(lane.status);
      const runLane = pendingSourceVariant ? {
        ...lane, runtime_overrides: target.candidate.runtime_overrides,
        effective_config: lane.effective_config && { ...lane.effective_config, runtime_overrides: {} },
      } : lane;
      try {
        await dispatch(sdk, target, { ...runLane, message_id: messageId }, turn.prompt, signal);
      }
      catch { signal.throwIfAborted(); }
      const saved = await confirm(sdk, id, signal);
      if (!laneHasReceipt(saved, turnId, messageId)) {
        throw new WriteUnconfirmedError("The run outcome couldn’t be confirmed. Check saved state.", { observed: saved });
      }
      return saved;
    },
    async setResponseFeedback(id, target, value, signal) {
      signal = signalFor(signal);
      const sdk = await client(signal);
      const context = await responseContext(sdk, id, target, signal);
      assertResponseWritable(context);
      const { assistant } = await readResponse(sdk, context.lane, signal);
      if (!assistant || assistant.feedback_enabled !== true || !validExperimentId(assistant.feedback_part_id)) {
        throw new WriteRejectedError("Feedback is unavailable for this response.");
      }
      const part = assistant.feedback_part_id;
      try {
        const receipt = await write(() => updateConversationPartFeedbackApiV1ConversationsConversationIdPartsPartIdFeedbackPatch({...sdk.request(),path:{conversation_id:context.lane.conversation_id,part_id:part},body:{feedback:value}}).then(({data})=>data));
        if (receipt.success !== true || receipt.conversation_id !== target.conversationId || receipt.part_id !== part ||
            receipt.feedback !== value) throw new WriteUnconfirmedError("The feedback receipt could not be verified.");
      } catch (error) {
        // A lost response can still be confirmed through the lane timeline. Never replay the mutation.
        if (!(error instanceof WriteUnconfirmedError)) throw error;
      }
      const saved = await confirm(sdk, id, signal);
      const lane = saved.turns.find(turn => turn.id === target.turnId)?.lanes.find(lane => lane.slotId === target.slotId &&
        lane.conversationId === target.conversationId && lane.messageId === target.messageId);
      const expected = value === null ? "None" : value === "thumbs_up" ? "Positive" : "Negative";
      if (lane?.feedbackPartId !== part || lane.feedback !== expected) {
        throw new WriteUnconfirmedError("Feedback could not be verified. Check the saved response.", { observed: saved });
      }
      return saved;
    },
    async getRunArtifact(id, response, artifactId, signal) {
      if (!validExperimentId(artifactId)) throw new ExperimentUnavailable();
      const target = { ...response };
      signal = signalFor(signal);
      const sdk = await client(signal);
      const authorizedArtifact = async (activeSdk: LabClient, activeSignal: AbortSignal) => {
        const { lane } = await responseContext(activeSdk, id, target, activeSignal);
        const { assistant } = await readResponse(activeSdk, lane, activeSignal);
        const text = typeof assistant?.content === "string" ? assistant.content : lane.content;
        const reference = assistant && savedExperimentChat(assistant, lane.conversation_id, text, lane.status, false).chat
          ?.flatMap(entry => entry.artifacts ?? []).find(item => item.id === artifactId);
        if (!reference) throw new ExperimentUnavailable("This artifact is unavailable for this response.");
        if (!(await authoringArtifacts(activeSdk.request,lane.conversation_id)).some(item => item.id === artifactId)) {
          throw new ExperimentUnavailable("This artifact is unavailable for this run.");
        }
        const artifact = await getArtifactApiV1ArtifactsArtifactIdGet({ ...activeSdk.request(), path:{artifact_id:artifactId} }).then(({data})=>parseArtifact(data));
        if (artifact.id !== artifactId || artifact.artifact_type !== reference.type ||
            artifact.conversation_id !== null && artifact.conversation_id !== lane.conversation_id) throw new ExperimentUnavailable();
        activeSignal.throwIfAborted();
        return { artifact, reference };
      };
      const { artifact, reference } = await authorizedArtifact(sdk, signal);
      const type = reference.type;
      const spec = type === "report" || nativeChatArtifactTypes.has(type) ? undefined :
        await listArtifactTypesApiV1ArtifactTypesGet({ ...sdk.request() }).then(({data})=>data.map(row=>parseArtifactTypeSummary(row))).then(types => types.find(item => item.name === type), () => undefined);
      signal.throwIfAborted();
      return {
        id: artifactId, type, title: artifactText(artifact.preview?.title) ?? artifactText(artifact.content.title) ?? reference.title,
        content: artifact.content, artifactState: artifact.state,
        generating: ["in_progress", "executing", "queued", "running"].includes(String(artifact.state.stream_status ?? artifact.state.status ?? "")),
        renderSpec: spec?.render_spec, mdxSource: spec?.mdx_source,
        ...savedChatArtifactReads(artifactId, type, artifact.content, async (assetSignal, read) => {
          const fence = signalFor(assetSignal);
          const assetSdk = await client(fence);
          const { artifact } = await authorizedArtifact(assetSdk, fence);
          const bytes = await read(assetSdk.request().client, artifact);
          fence.throwIfAborted();
          return bytes;
        }),
      };
    },
    async getResponseTrace(id, target, signal) {
      signal = signalFor(signal);
      const sdk = await client(signal);
      const { lane, laneInfo } = await responseContext(sdk, id, target, signal);
      const assistant = await readTraceResponse(sdk, lane, signal);
      if (!assistant) throw new ExperimentUnavailable("No trace is recorded for this response.");
      return responseTrace(assistant, recordedScope(laneInfo.creation_scope));
    },
    async getResponseDebug(id, target, signal) {
      signal = signalFor(signal);
      const sdk = await client(signal);
      const { lane } = await responseContext(sdk, id, target, signal);
      const [assistantResult, traceResult] = await Promise.allSettled([
        readTraceResponse(sdk, lane, signal),
        getConversationTraceViewApiV1ConversationsConversationIdTraceGet({ ...sdk.request(), path:{conversation_id:lane.conversation_id} }).then(({data})=>parseAgentLabTraceResponse(data)),
      ]);
      signal.throwIfAborted();
      if (assistantResult.status === "rejected") throw assistantResult.reason;
      const assistant = assistantResult.value;
      if (!assistant || !assistant.unifiedEvents.length) throw new ExperimentUnavailable("No trace is recorded for this response.");
      if (traceResult.status === "rejected") throw traceResult.reason;
      const trace = traceResult.value;
      if (trace.conversation_id !== lane.conversation_id) throw new ExperimentUnavailable();
      return responseTraceDebug(trace, assistant);
    },
    async promoteResponse(id, target, draft, signal) {
      signal = signalFor(signal);
      const sdk = await client(signal);
      const context = await responseContext(sdk, id, target, signal);
      const slot = assertResponseWritable(context);
      const name = draft.name.trim(), description = draft.description.trim();
      if (!name || [...name].length > 255 || [...description].length > 2000) {
        throw new WriteRejectedError("Enter an agent name of up to 255 characters and a description of up to 2,000 characters.");
      }
      const key = promotionKey(id, target);
      if (promotions.has(key)) throw new WriteUnconfirmedError("Check the agent catalog for the existing promotion.");
      const request = { name, description };
      promotions.set(key, null);
      candidatesCache.clear();
      try {
        const created = await write(async () => promoteAgentLabResponseApiV1AgentLabSessionsSessionIdMessagesMessageIdResponsesCandidateIdPromotePost({...sdk.request(),path:{session_id:id,message_id:target.turnId,candidate_id:target.slotId},body:request}).then(({data})=>parseAgentLabPromotedAgent(data)));
        if (!validExperimentId(created.agent_id) || created.agent_id === slot.agentId || created.name !== name) {
          throw new WriteUnconfirmedError("The new agent identity could not be verified.");
        }
        const receipt = { id: created.agent_id, name: created.name, parentId: slot.parentId ?? slot.agentId };
        promotions.set(key, receipt);
        return await confirmPromotion(sdk, receipt, signal);
      } catch (error) {
        if (error instanceof WriteRejectedError) promotions.delete(key);
        throw error;
      }
    },
    async checkPromotion(id, target, signal) {
      signal = signalFor(signal);
      const sdk = await client(signal);
      await responseContext(sdk, id, target, signal);
      const receipt = promotions.get(promotionKey(id, target));
      return receipt ? confirmPromotion(sdk, receipt, signal) : null;
    },
    async validateEvaluation(id, draft, key, signal) {
      signal = signalFor(signal);
      const sdk = await client(signal);
      const { session, info } = await readSession(sdk, id, signal);
      const view = sessionProjection(session, info, new Map(), new Map(), evaluationAdmin && !nested);
      if (!view.evaluation || !view.canPrepareEvaluation || !validExperimentId(key) ||
          !validEvaluationCap(draft.maximumCost) || !["attempt", "question_set"].includes(draft.scope) ||
          !draft.candidateIds.length ||
          draft.candidateIds.length > (draft.scope === "attempt" ? 2 : 1) ||
          new Set(draft.candidateIds).size !== draft.candidateIds.length ||
          draft.candidateIds.some(id => !view.validationCandidateIds?.includes(id))) {
        throw new WriteRejectedError("Choose an eligible variant and a positive cost cap.");
      }
      try {
        return await write(async () => validateExperimentEvaluation(draft, id, view.evaluation!,
          (await evaluateLabConfigurationsApiV1AgentLabSessionsSessionIdEvaluationsPost({...sdk.request(),path:{session_id:id},
            headers:{"Idempotency-Key":key},body:{candidate_ids:draft.candidateIds,scope:draft.scope,max_cost_usd:draft.maximumCost},
          })).data));
      } catch (error) {
        const status = (error instanceof Error ? error.cause : error) as { status_code?: number } | undefined;
        if ([404, 405, 501].includes(status?.status_code ?? 0)) {
          throw new WriteRejectedError("Lab validation is unavailable in this deployment.");
        }
        if (status?.status_code === 403) throw new WriteRejectedError("This account cannot validate configurations.");
        throw error;
      }
    },
    async updateRecommendations(id, change, signal) {
      signal = signalFor(signal);
      const sdk = await client(signal);
      const { session, info } = await readSession(sdk, id, signal);
      const view = sessionProjection(session, info, new Map(), new Map(), evaluationAdmin && !nested);
      if (view.evaluation) {
        if (!view.canPrepareEvaluation) throw new WriteRejectedError("This evaluation experiment is read only.");
      } else {
        requireTenantExecution();
        requireExecutionScope(info);
        if (!canEditExperiment(view)) throw new WriteRejectedError("This experiment is read only.");
      }
      if (change.action === "generate" && !view.evaluation && (!session.source_seed || !change.feedback.trim())) {
        throw new WriteRejectedError("Choose a saved answer and describe what you’d like to improve.");
      }
      if (change.action === "generate" && !session.messages.some(message => message.lanes.some(lane => lane.status === "completed"))) {
        throw new WriteRejectedError("Complete a comparison before requesting recommendations.");
      }
      if (change.action !== "generate" && !session.auto.proposals.some(item =>
        item.proposal.id === change.proposalId && ["recommended", "edited"].includes(item.status))) {
        throw new WriteRejectedError("This proposal is no longer open.");
      }
      await write(async()=>{
        const options=sdk.request();
        const result=change.action==="generate"
          ? await generateAgentLabRecommendationsApiV1AgentLabSessionsSessionIdRecommendationsPost({...options,path:{session_id:id},body:{feedback:change.feedback.trim()?{text:change.feedback.trim()}:{}}})
          : change.action==="approve"
          ? await approveAgentLabRecommendationApiV1AgentLabSessionsSessionIdRecommendationsProposalsProposalIdApprovePost({...options,path:{session_id:id,proposal_id:change.proposalId}})
          : await rejectAgentLabRecommendationApiV1AgentLabSessionsSessionIdRecommendationsProposalsProposalIdRejectPost({...options,path:{session_id:id,proposal_id:change.proposalId}});
        if(!session.responseWire)parseAgentLabSession(result.data);
      });
      return confirm(sdk, id, signal);
    },
  };
}

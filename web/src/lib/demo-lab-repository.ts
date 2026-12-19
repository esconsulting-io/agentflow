import type { ModelInfo } from "./responses/models.ts";
import { ExperimentUnavailable, canEditExperiment, experimentKinds, maxExperimentCandidates, validateSetup } from "./experiments.ts";
import type { ExperimentCandidate, ExperimentCandidateDetails, ExperimentSession, ExperimentsRepository } from "./experiments.ts";
import type { Experiment, LabConversation, LabRepository, Lane, Turn } from "./agent-lab.ts";
import type { ChatArtifact, ChatEntry, ChatTurnItem } from "./live-chat.ts";

type Row = Record<string, unknown>;
const isRow = (value: unknown): value is Row => value !== null && typeof value === "object" && !Array.isArray(value);
const isText = (value: unknown): value is string => typeof value === "string" && Boolean(value.trim());
const isRecordId = (value: unknown): value is string => isText(value) && value !== "." && value !== ".." &&
  !value.includes("/") && !/[\uD800-\uDFFF]/u.test(value);
const isFeedback = (value: unknown): value is Lane["feedback"] => typeof value === "string" && ["Positive", "Negative", "None"].includes(value);

function baseRows(value: unknown): Row[] {
  if (!Array.isArray(value)) throw new Error("Invalid Agent Lab catalog.");
  const ids = new Set<string>();
  return value.map(row => {
    if (!isRow(row) || !isRecordId(row.id) || ids.has(row.id) || !isText(row.title) ||
      !isText(row.updated) || !Number.isFinite(Date.parse(row.updated))) throw new Error("Invalid Agent Lab identity.");
    ids.add(row.id); return row;
  });
}
function turns(value: unknown, candidates: readonly string[]): Turn[] {
  if (!Array.isArray(value)) throw new Error("Invalid saved turns.");
  return value.map(turn => {
    if (!isRow(turn) || typeof turn.prompt !== "string" || !Array.isArray(turn.lanes)) throw new Error("Invalid saved turn.");
    const names = new Set<string>();
    const lanes = turn.lanes.map(lane => {
      if (!isRow(lane) || !isText(lane.name) || !candidates.includes(lane.name) || names.has(lane.name) ||
        typeof lane.content !== "string" || !isFeedback(lane.feedback) || lane.error !== undefined && !isText(lane.error)) throw new Error("Invalid saved lane.");
      names.add(lane.name);
      return { name: lane.name, content: lane.content, feedback: lane.feedback, ...(lane.error ? { error: lane.error as string } : {}) };
    });
    return { prompt: turn.prompt, lanes };
  });
}

export function parseExperiments(value: unknown): Experiment[] {
  return baseRows(value).map(row => {
    if (!isText(row.type) || !Array.isArray(row.candidates) || row.candidates.length < 2 || row.candidates.length > 3 ||
      !row.candidates.every(isText) || new Set(row.candidates).size !== row.candidates.length) throw new Error("Invalid comparison candidates.");
    return { id: row.id as string, title: row.title as string, type: row.type, updated: row.updated as string,
      candidates: [...row.candidates], turns: turns(row.turns, row.candidates) };
  });
}
export function parseLabConversations(value: unknown): LabConversation[] {
  return baseRows(value).map(row => {
    if (!isText(row.owner) || !isText(row.agent) || !isFeedback(row.feedback)) throw new Error("Invalid conversation metadata.");
    return { id: row.id as string, title: row.title as string, owner: row.owner, agent: row.agent,
      feedback: row.feedback, updated: row.updated as string, turns: turns(row.turns, [row.agent]) };
  });
}

const demoRunModels: ModelInfo[] = [
  { id: "gpt-5.4", name: "GPT-5.4", provider: "openai" },
  { id: "claude-sonnet-4-6", name: "Claude Sonnet 4.6", provider: "anthropic" },
].map(model => ({
  ...model, description: null, available: true, availability_reason: null, assigned_helpers: [],
  supported_reasoning_efforts: ["low", "medium", "high"], default_reasoning_effort: null, supported_text_verbosity: null,
  provider_accessible: true, provider_access_reason: null, byo_allowed: false, pricing_mode: null,
  cost_per_1k_tokens: null, cost_per_1k_tokens_exact: null, max_tokens: null, released_at: "",
  capabilities: {
    context_window: 128_000, supports_vision: true, supports_streaming: true, supports_tools: true,
    supports_reasoning: true, supports_text_verbosity: false, reasoning: null, supports_json_schema_response_format: true,
    supported_sampling_parameters: ["temperature", "top_p", "frequency_penalty", "presence_penalty"],
    supports_sampling_parameters: true, supports_top_p: true,
  },
}));

const demoRunModel = demoRunModels[0].id;
const candidateCatalog: ExperimentCandidate[] = [
  { id: "support", agentId: "support", parentId: null, name: "Support Guide", available: true, runtimeDefaults: { model: demoRunModel } },
  { id: "onboarding", agentId: "onboarding", parentId: null, name: "Onboarding Specialist", available: true, runtimeDefaults: { model: demoRunModel } },
  { id: "projects", agentId: "projects", parentId: null, name: "Project Assistant", available: true, runtimeDefaults: { model: demoRunModel } },
];

const onboardingChecklist: ChatArtifact = {
  id: "onboarding-checklist", type: "report", title: "Workspace onboarding checklist", generating: false,
  content: { title: "Workspace onboarding checklist", content: "1. Accept the workspace invitation.\n2. Confirm your team and access.\n3. Complete your profile." },
};

const refundChecklist: ChatArtifact = {
  id: "refund-review-checklist", type: "report", title: "Refund review checklist", generating: false,
  content: { title: "Refund review checklist", content: "1. Find the charge date and account email.\n2. Check the terms for the plan.\n3. Ask billing to confirm eligibility." },
};

type DemoActivity = {
  reasoning?: string;
  tool?: { name: string; text: string };
  report?: ChatArtifact;
};
const onboardingActivity: DemoActivity = {
  reasoning: "**Check workspace access**\nThe invitation and team assignment are required before the rest of the checklist.",
  tool: { name: "Search onboarding guide", text: "Found the workspace setup checklist." },
};
const savedActivities: Readonly<Record<string, Partial<Record<number, readonly DemoActivity[]>> | undefined>> = {
  onboarding: { 2: [onboardingActivity, { report: onboardingChecklist }] },
  "refund-consistency": { 1: [
    { reasoning: "**Check the plan terms**\nRefund eligibility depends on the plan and when the charge was made.",
      tool: { name: "Search billing policy", text: "Found the refund eligibility section." } },
    { tool: { name: "Search billing help center", text: "Found the contact details for the billing team." } },
    { report: refundChecklist },
  ] },
};

function demoChat(lane: Lane, messageId: string, { reasoning, tool, report }: DemoActivity): ChatEntry[] {
  const id = messageId + ":response";
  const callId = id + ":tool";
  const timeline: ChatTurnItem[] = [];
  if (reasoning) timeline.push({ kind: "reasoning", id: id + ":reasoning", text: reasoning });
  if (tool) timeline.push({ kind: "call", callId });
  timeline.push({ kind: "text", text: lane.content });
  if (report) timeline.push({ kind: "artifact", id: report.id });
  const reply: ChatEntry = {
    id, kind: "assistant", text: lane.content, status: "completed", timeline,
    ...(report && { artifacts: [{ id: report.id, type: report.type, title: report.title, state: "ready" }] }),
  };
  return tool ? [reply, { id: callId, parentId: id, kind: "tool", ...tool, status: "completed" }] : [reply];
}

function demoRunDetails(run: number): ExperimentCandidateDetails {
  const runResources = [
    {
      tool: { id: "lookup-account", name: "Account lookup" },
      base: { id: "support-guides", name: "Support guides" },
      skill: { id: "skill-support", name: "Customer support triage" },
      artifact: { id: "checklist", name: "Checklist" },
    },
    {
      tool: { id: "lookup-product", name: "Product lookup" },
      base: { id: "product-docs", name: "Product documentation" },
      skill: { id: "skill-onboarding", name: "Customer onboarding" },
      artifact: { id: "setup-guide", name: "Setup guide" },
    },
    {
      tool: { id: "search-projects", name: "Project search" },
      base: { id: "team-wiki", name: "Team wiki" },
      skill: { id: "skill-research", name: "Research and summarize" },
      artifact: { id: "project-brief", name: "Project brief" },
    },
  ][run % maxExperimentCandidates];
  return {
    description: "",
    runtime: { model: demoRunModel, reasoning: { mode: "effort", effort: "medium" }, temperature: [0.3, 0.5, 0.1][run % 3], max_tokens: run ? 4096 : 2048, top_p: 1, frequency_penalty: 0, presence_penalty: 0 },
    instructions: [
      "## Role\nHelp the user complete the task in their workspace.",
      `## Sources\nUse ${runResources.base.name} to verify the steps.`,
      "## Response style\nLead with one action and use a short checklist for follow-up steps.",
    ].join("\n\n"),
    resources: {
      tools: [{ id: "search-help", name: "Help center search" }, runResources.tool],
      knowledge: [runResources.base],
      skills: [{ id: "skill-documents", name: "Document review" }, runResources.skill],
      artifacts: [runResources.artifact],
      guardrails: [{ id: "sensitive-data", name: "Sensitive data", description: "Keep sensitive account details out of responses." }],
    },
  };
}

// The explicitly gated preview owns its synthetic catalog and resets new work on reload.
export function createDemoLabRepository(): LabRepository & ExperimentsRepository {
  const created = new Map<string, ExperimentSession>();
  const findCandidate = (id: string) => {
    const candidate = candidateCatalog.find(item => item.id === id);
    if (!candidate) throw new ExperimentUnavailable("Candidate unavailable.");
    return { ...candidate, id: crypto.randomUUID() };
  };
  function edit(id: string, signal: AbortSignal) {
    signal.throwIfAborted();
    const session = created.get(id);
    if (!session || !canEditExperiment(session)) throw new ExperimentUnavailable("This experiment is read only.");
    return session;
  }
  function save(session: ExperimentSession) {
    session.updated = new Date().toISOString();
    session.candidates = session.slots.map(slot => slot.name);
    created.set(session.id, session);
    return structuredClone(session);
  }
  async function read(file: string, signal: AbortSignal) {
    const response = await fetch(`/demo/lab/${file}.json`, { signal, cache: "no-store" });
    if (!response.ok) throw new Error("Could not load the demo Agent Lab catalog.");
    return response.json();
  }
  const fixtures = async (signal: AbortSignal) => parseExperiments(await read("experiments", signal)).map(experiment => {
    const activities = savedActivities[experiment.id];
    if (!activities) return experiment;
    return { ...experiment, turns: experiment.turns.map((turn, index) => {
      const id = `${experiment.id}-turn-${index + 1}`;
      return { ...turn, id, lanes: turn.lanes.map(lane => {
        const run = experiment.candidates.indexOf(lane.name);
        const conversationId = `${experiment.id}-run-${run + 1}`;
        const messageId = `${id}-run-${run + 1}`;
        const activity = activities[index + 1]?.[run];
        return { ...lane, slotId: lane.name, conversationId, messageId, ...(activity && { chat: demoChat(lane, messageId, activity) }) };
      }) };
    }) };
  });

  return {
    mode: "demo", executionUnavailable: null,
    async listExperiments(signal) { return [...structuredClone([...created.values()]), ...await fixtures(signal)]; },
    async listConversations(signal) { return parseLabConversations(await read("conversations", signal)); },
    async listModels(signal) { signal.throwIfAborted(); return structuredClone(demoRunModels); },
    async listCandidates(signal) { signal.throwIfAborted(); return structuredClone(candidateCatalog); },
    async getExperiment(id, signal) {
      signal.throwIfAborted();
      const session = created.get(id);
      if (!session) throw new ExperimentUnavailable();
      return structuredClone(session);
    },
    async getRunArtifact(id, target, artifactId, signal) {
      signal.throwIfAborted();
      const experiment = created.get(id) ?? (await fixtures(signal)).find(item => item.id === id);
      const lane = experiment?.turns.find(turn => turn.id === target.turnId)?.lanes.find(item =>
        item.slotId === target.slotId && item.conversationId === target.conversationId && item.messageId === target.messageId);
      const report = [onboardingChecklist, refundChecklist].find(item => item.id === artifactId);
      if (!report || !lane?.chat?.some(entry => entry.artifacts?.some(item => item.id === artifactId))) {
        throw new ExperimentUnavailable();
      }
      return structuredClone(report);
    },
    async getCandidateDetails(id, slotId, signal) {
      signal.throwIfAborted();
      const session = created.get(id);
      if (session) {
        const slot = session.slots.find(candidate => candidate.id === slotId);
        const run = candidateCatalog.findIndex(candidate => candidate.id === slot?.agentId);
        if (run < 0) throw new ExperimentUnavailable();
        return demoRunDetails(run);
      }
      const record = (await fixtures(signal)).find(experiment => experiment.id === id);
      const run = record?.candidates.indexOf(slotId) ?? -1;
      if (run < 0) throw new ExperimentUnavailable();
      return demoRunDetails(run);
    },
    async createExperiment(setup, signal) {
      signal.throwIfAborted();
      const title = validateSetup(setup, candidateCatalog);
      const kind = experimentKinds.find(item => item.id === setup.kind)!;
      return save({
        id: `demo-${crypto.randomUUID()}`, title: title || "New experiment", type: kind.label,
        candidates: [], updated: "", turns: [], slots: setup.candidateIds.map(findCandidate),
        canChangeSlots: true, access: "owner", readOnly: false,
      });
    },
    async updateSlot(id, change, signal) {
      const session = edit(id, signal);
      const index = "slotId" in change ? session.slots.findIndex(slot => slot.id === change.slotId) : -1;
      if (change.action !== "configure" && !session.canChangeSlots) throw new Error("Run slots lock after the first prompt.");
      if ("slotId" in change && (index < 0 || index === 0 && change.action !== "configure")) throw new Error("The baseline run stays pinned.");
      switch (change.action) {
        case "add":
          if (session.slots.length >= maxExperimentCandidates) throw new Error("Choose up to three runs.");
          session.slots.push(findCandidate(change.candidateId)); break;
        case "replace": session.slots[index] = findCandidate(change.candidateId); break;
        case "remove": session.slots.splice(index, 1); break;
        case "configure": session.slots[index].overrides = structuredClone(change.overrides); break;
      }
      return save(session);
    },
    async sendPrompt(id, prompt, signal) {
      const session = edit(id, signal);
      if (!prompt.trim()) throw new Error("Enter a prompt.");
      const turnId = crypto.randomUUID();
      session.turns.push({ id: turnId, prompt: prompt.trim(), lanes: session.slots.map(slot => {
        const messageId = `${turnId}-${slot.id}`;
        const lane: Lane = {
          slotId: slot.id, name: slot.name, feedback: "None", status: "completed",
          content: `Simulated response from ${slot.name}.`, conversationId: slot.id, messageId,
        };
        if (session.slots.length === maxExperimentCandidates && session.type === "Compare agents") {
          if (slot.agentId === "support") lane.chat = demoChat(lane, messageId, onboardingActivity);
          if (slot.agentId === "onboarding") lane.chat = demoChat(lane, messageId, { report: onboardingChecklist });
        }
        return lane;
      }) });
      session.canChangeSlots = false;
      return save(session);
    },
  };
}

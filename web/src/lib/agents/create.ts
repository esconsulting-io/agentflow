// Agent repository domain: specialist creation and scope setup. Owner: P01, then P07 (see docs/workflows/scenes/README.md).
// P01 adds the creation drafts, the catalog reads a new agent chooses from and the create request.
import {
  listAgentSubAgentsApiV1AgentsAgentIdSubAgentsGet, listArtifactTypesApiV1ArtifactTypesGet,
  listCatalogSkillsApiV1SkillsGet, listCatalogToolsApiV1ToolsGet, listGuardrailsApiV1GuardrailsGet,
  listKnowledgeBasesApiV1KnowledgeBasesGet, putScopedResourceBindingApiV1AdminScopesResourceBindingsPut,
} from "@es-agentflow/sdk";
import { parseAgent } from "../responses/agents.ts";
import { parseArtifactTypeSummary } from "../responses/artifacts.ts";
import { parseGuardrailSummary } from "../responses/guardrails.ts";
import { parseKnowledgeBaseSummary } from "../responses/knowledge-bases.ts";
import { parseSkill } from "../responses/skills.ts";
import { parseToolSummary } from "../responses/tools.ts";
import { parseScopedResourceBinding } from "../responses/resources/admin_scopes.ts";
import type { KnowledgeBaseSummary } from "../responses/knowledge-bases.ts";
import type { ModelInfo } from "../responses/models.ts";
import type { ScopePath, ScopedResourceBinding } from "../responses/resources/admin_scopes.ts";
import type { AgentCreateOptions as SubAgentCreateOptions } from "../responses/resources/agents.ts";
import type { AgentSummary } from "../agents.ts";
import { sdkRecordIcon } from '../record-icons.ts';
import type { CreationSession, CreationSetupStep } from "./creation-session.ts";
import { operations } from "./errors.ts";
import type { SdkAgentsContext } from "./sdk-context.ts";
import { availability, labelFor, policy, sameScope } from "./sdk-context.ts";
import { WriteRejectedError } from "./write-outcome.ts";
import type { WriteOutcome } from "./write-outcome.ts";

// ---- Creation drafts (local until Create) -------------------------------------------------------
export interface CreationIdentity { name: string; description: string; label: string; icon?: string; iconColor: string | null }
/** Tenant defaults are a source, not a list: `useDefaults` resolves the tenant's default guardrails at submission. */
export interface CreationGuardrails { useDefaults: boolean; ids: string[] }

export interface CreationResolved {
  model: string; guardrailIds: string[] | null; knowledgeBases: boolean;
  /** IDs of every specialist under the agent the create is posted under, read right before the create request; null when that read failed. */
  specialistsBefore: string[] | null;
  /**
   * P07: names the repository (and so the workspace scope) this create was started in. Scope setup
   * and its retries run through that repository only, whatever the workspace shows by then.
   */
  operation?: string;
}
/** A specialist under the main agent, as the check after an uncertain create reads it. */
export interface CreationSpecialist { id: string; name: string; description: string; createdAt: string }
export const creationResourceKinds = ["skills", "artifacts", "tools", "knowledge-bases"] as const;
export type CreationResourceKind = typeof creationResourceKinds[number];
export type CreationCatalogKind = CreationResourceKind | "guardrails";
declare module "./drafts.ts" {
  interface CreationDrafts {
    "config.identity": CreationIdentity;
    /** The full parent-ID set, including empty. */
    "config.parents": string[];
    /** The chosen model; "" is Default, resolved to a concrete model at submission. */
    "config.model": string;
    "resources.skills": string[];
    "resources.artifacts": string[];
    "resources.tools": string[];
    "resources.knowledge-bases": string[];
    "resources.guardrails": CreationGuardrails;
    "create.resolved": CreationResolved;
  }
}

// ---- Identity rules (catalog W02: trimmed name 2–50, nonblank description up to 500) -----------
export const nameBounds = { min: 2, max: 50 } as const, descriptionMax = 500;
const remaining = (length: number, max: number) => length > max ? `${length - max} over the limit.` : `${max - length} remaining.`;
export function nameFeedback(value: string) { return `Use ${nameBounds.min}–${nameBounds.max} characters. ${remaining(value.trim().length, nameBounds.max)}`; }
export function descriptionFeedback(value: string) { return `Up to ${descriptionMax} characters. ${remaining(value.trim().length, descriptionMax)}`; }
export const nameValid = (value: string) => value.trim().length >= nameBounds.min && value.trim().length <= nameBounds.max;
export const descriptionValid = (value: string) => value.trim().length > 0 && value.trim().length <= descriptionMax;
export const identityValid = (identity: CreationIdentity | undefined) => Boolean(identity && nameValid(identity.name) && descriptionValid(identity.description));
/** What the workspace calls the draft: an explicit label wins over the internal name. */
export const creationTitle = (identity: CreationIdentity | undefined) => identity?.label.trim() || identity?.name.trim() || "New agent";

/** A model that can run for this workspace: available and not blocked by provider access. */
export const executable = (model: ModelInfo) => model.available !== false && model.provider_accessible !== false;
/** Default resolves to the first executable runtime model; an explicit choice must itself be executable. */
export function resolveModel(chosen: string, models: readonly ModelInfo[]): string | null {
  if (chosen) return models.some(model => model.id === chosen && executable(model)) ? chosen : null;
  return models.find(executable)?.id ?? null;
}

// ---- Repository -------------------------------------------------------------------------------
export interface CreationChoice { id: string; label: string; description: string; group?: string; available: boolean }
export interface CreationGuardrailChoice extends CreationChoice { tenantDefault: boolean }
export interface CreateRepository {
  /**
   * SDK: `agents.subagents.create`. Resolves the created row with its permanent ID. A non-empty
   * parent set must include the request-path agent. An explicit empty set creates a parentless
   * agent through the main agent's administration route; it does not attach the main agent.
   */
  createSpecialist(input: SubAgentCreateOptions): Promise<AgentSummary>;
  /** SDK: `models.list` — runtime models a new agent can use. */
  creationModels(signal: AbortSignal): Promise<ModelInfo[]>;
  /** SDK: `tools.catalog`, `skills.list`, `artifacts.list_types`, `knowledge_bases.list` — one catalog, read on its own. */
  creationCatalog(kind: CreationResourceKind, signal: AbortSignal): Promise<CreationChoice[]>;
  /** SDK: `settings.list_guardrails` — the tenant's guardrails; `tenantDefault` marks the ones a new agent gets by default. */
  creationGuardrails(signal: AbortSignal): Promise<CreationGuardrailChoice[]>;

  creationSpecialists(signal: AbortSignal, parentIds?: readonly string[]): Promise<CreationSpecialist[]>;
  /** The row of an agent this repository knows, including one it has just created. Null if unknown. */
  knownAgent(id: string): Promise<AgentSummary | null>;
  /** The scope writes a new agent needs in this repository's scope, in order. Empty at tenant scope. Reads nothing. */
  creationScopePlan(): Promise<ScopeSetupPlanStep[]>;
  /**
   * SDK: `admin.scopes.upsert_resource_binding`, one request. `p07.suppress-product` saves a `remove`
   * binding at the product so its other scopes do not inherit the agent; `p07.enable-scope` saves an
   * `add` binding at this repository's scope that makes the agent available there and records the
   * scope as its creation scope. A refusal passes through; a request with no definite answer is a
   * WriteUnconfirmedError, to be settled with `createdScopeSetup` before any retry.
   */
  setUpCreatedScope(id: string, step: ScopeSetupStep): Promise<void>;
  /** SDK: `admin.scopes.get_effective_config` — which scope-setup steps the saved bindings show as done for this agent. */
  createdScopeSetup(id: string, signal: AbortSignal): Promise<ScopeSetupStep[]>;
}
/** Every operation of CreateRepository. Keep it complete: the compiler rejects a missing name. */
export const createOperations = operations<CreateRepository>()(["createSpecialist", "creationModels", "creationCatalog", "creationGuardrails", "creationSpecialists", "knownAgent", "creationScopePlan", "setUpCreatedScope", "createdScopeSetup"]);

// ---- Scope setup after the create (P07; source: Xplor useAgentsSettingsPanel.ts saveSubAgent) -----
export const scopeSetupSteps = ["p07.suppress-product", "p07.enable-scope"] as const;
export type ScopeSetupStep = typeof scopeSetupSteps[number];
/** One scope write of a create, with what it does in words (no IDs). */
export interface ScopeSetupPlanStep { id: ScopeSetupStep; label: string }
const productOf = (scope: ScopePath) => scope.path.findIndex(ref => ref.scope_type === "product");
/**
 * The writes that follow a create at `scope`, in order. Below a product, the product first stops
 * passing the agent to its scopes, then the selected scope gets it; at a product, only the second;
 * at tenant scope, none.
 */
export function scopeSetupPlan(scope: ScopePath | null): ScopeSetupPlanStep[] {
  if (!scope) return [];
  const product = productOf(scope), below = product >= 0 && !sameScope(scope.path[product], scope.scope);
  return [
    ...(below ? [{ id: "p07.suppress-product" as const, label: `Make it unavailable across ${labelFor(scope, scope.path[product])}` }] : []),
    { id: "p07.enable-scope" as const, label: `Make it available at ${labelFor(scope, scope.scope)}` },
  ];
}
/** The selected scope's name, as the list and notices say it. Null at tenant scope. */
export const creationScopeLabel = (scope: ScopePath | null) => scope ? labelFor(scope, scope.scope) : null;
/** The binding each step saves. The documents are the ones Xplor writes, which `policy` and `availability` read back. */
function scopeBinding(scope: ScopePath, step: ScopeSetupStep) {
  const creation = { scoped_creation_scope_type: scope.scope.scope_type, scoped_creation_scope_id: scope.scope.scope_id };
  if (step === "p07.enable-scope") return { scope_type: scope.scope.scope_type, scope_id: scope.scope.scope_id, path: scope.path, binding_action: "add" as const, binding_document: { enabled: true, scoped_creation: true, ...creation } };
  const product = productOf(scope);
  return { scope_type: scope.path[product].scope_type, scope_id: scope.path[product].scope_id, path: scope.path.slice(0, product + 1), binding_action: "remove" as const, binding_document: { enabled: false, ...creation } };
}
/** Which steps the saved bindings show as done for one agent. */
export function scopeSetupDone(scope: ScopePath | null, bindings: readonly ScopedResourceBinding[], id: string): ScopeSetupStep[] {
  if (!scope) return [];
  return scopeSetupPlan(scope).map(step => step.id).filter(step => {
    const wanted = scopeBinding(scope, step);
    return bindings.some(binding => binding.resource_type === "sub_agent" && binding.resource_id === id && sameScope(binding, wanted) && binding.binding_action === wanted.binding_action
      && (step !== "p07.enable-scope" || binding.binding_document.scoped_creation === true));
  });
}
/**
 * What is true of a created agent while these setup steps are missing, in words: what the user is
 * left with if setup is never finished, and whether anything else in the app can still finish it.
 * `uncertain` is a step that was sent with no definite answer. How the list reads the bindings is
 * in ./sdk-context.ts (`policy`, `availability`): the product's binding already names the creation
 * scope, so once it is saved the agent belongs to that scope and only its availability there is missing.
 */
export function unfinishedSetupEffect(scope: ScopePath | null, name: string, pending: readonly string[], uncertain: string | null = null): string {
  if (!scope) return "";
  const product = productOf(scope), here = labelFor(scope, scope.scope), across = product >= 0 ? labelFor(scope, scope.path[product]) : here;
  const below = scopeSetupPlan(scope).some(step => step.id === "p07.suppress-product");
  const open = `${name} stays available to the whole tenant, not only ${here}. It isn’t recorded as created at ${here}, so it can’t be edited from ${here}`;
  const never = "Nothing else in this app can finish that later.";
  const owned = `${name} is recorded as created at ${here} and can be edited there`;
  const switchOn = `Its Available switch on the Agents list can make it available at ${here}.`;
  if (uncertain === "p07.suppress-product") return `It isn’t known whether the last step was saved. If it wasn’t: ${open}. ${never} If it was: ${owned}, but it is unavailable across ${across}. ${switchOn}`;
  if (uncertain === "p07.enable-scope") return below ? `It isn’t known whether ${name} was made available at ${here}. ${owned}; the Agents list shows whether it is available, and its Available switch there can change that.`
    : `It isn’t known whether the last step was saved. If it wasn’t: ${open}. ${never}`;
  if (!below || pending.includes("p07.suppress-product")) return `${open}. ${never}`;
  return `${owned}, but it stays unavailable across ${across}, including ${here}. ${switchOn}`;
}
/** The same, in one short sentence, for a dialog whose question is something else (leaving the page). */
export function unfinishedSetupSummary(scope: ScopePath | null, name: string, pending: readonly string[], uncertain: string | null = null): string {
  if (!scope) return "";
  const here = labelFor(scope, scope.scope), below = scopeSetupPlan(scope).some(step => step.id === "p07.suppress-product");
  if (uncertain) return "One step may not have been saved.";
  return !below || pending.includes("p07.suppress-product") ? `Until it is, ${name} is available to the whole tenant, not only ${here}.` : `Until it is, ${name} is unavailable at ${here}.`;
}
/**
 * Every available knowledge base. `knowledge_bases.list` is the one catalog read the SDK pages
 * (100 rows per request by default), so it is read until a page is empty or brings nothing new: a
 * server that caps `limit` or ignores `offset` still ends the loop. The same rule as the saved
 * agent's read in ./resources.ts, which is private to that module.
 */
async function everyKnowledgeBase(request: ReturnType<SdkAgentsContext["core"]>) {
  const all: KnowledgeBaseSummary[] = [], seen = new Set<string>();
  for (let page = 0; page < 500; page++) {
    const rows = (await listKnowledgeBasesApiV1KnowledgeBasesGet({ ...request(), query: { include_unavailable: false, management_view: false, limit: 100, offset: all.length } })).data.map(row => parseKnowledgeBaseSummary(row)).filter(row => !seen.has(row.id));
    if (!rows.length) break;
    for (const row of rows) { seen.add(row.id);all.push(row); }
  }
  return all;
}
export function sdkCreate(context: SdkAgentsContext): CreateRepository {
  const mainAgent = () => [...context.handles.values()].find(handle => handle.row.kind === "main");
  /** Empty/omitted parents use the main administration route; a non-empty set uses one of its parents. */
  const pathAgent = (parentIds: readonly string[] | undefined) => {
    const main = mainAgent();
    if (!parentIds?.length) return main?.id;
    return main && parentIds.includes(main.id) ? main.id : parentIds[0];
  };
  /** What the list would show for a specialist, from the bindings known so far. */
  const scoped = (id: string) => context.effective ? { ...policy(id, context.effective.resource_bindings, context.scope), ...availability(id, context.effective, context.scope) } : null;
  return {
    async createSpecialist(input) {
      const parent = pathAgent(input.parent_ids);
      if (!parent) throw new WriteRejectedError("There is no main agent to create this agent under.");
      if (!context.handles.has(parent)) throw new WriteRejectedError("A chosen parent agent is not available in this workspace.");
      const writer = context.writer(), sdk = writer.sdk;
      const created = await writer.send(() => sdk.agents.create({ ...input, parent_ids: input.parent_ids ?? [parent] }));
      // Until scope setup has run, a new agent has no scope of its own: it is listed as created at Tenant.
      const row: AgentSummary = { id: created.id, name: created.display_name || created.label || created.name, description: created.description, ...sdkRecordIcon(created), kind: "specialist", available: created.available, availabilitySetAt: "Tenant", createdAt: "Tenant", editable: context.scope === null, ...scoped(created.id), ...(context.scope === null ? { available: created.available } : {}) };
      // Known at once, so its detail can open even if the catalog read that follows fails (P07.C).
      if (!context.handles.has(row.id)) context.handles.set(row.id, { id: row.id, root: parent, sub: true, row });
      return row;
    },
    async creationSpecialists(signal, parentIds) {
      const parent = pathAgent(parentIds);
      if (!parent) throw new Error("There is no main agent.");
      const rows = (await listAgentSubAgentsApiV1AgentsAgentIdSubAgentsGet({ ...context.core(signal)(), path: { agent_id: parent }, query: context.listOptions() })).data.map(row => parseAgent(row));signal.throwIfAborted();
      return rows.map(row => ({ id: row.id, name: row.name, description: row.description, createdAt: row.created_at?.toISOString() ?? "" }));
    },
    async creationScopePlan() { return scopeSetupPlan(context.scope); },
    async setUpCreatedScope(id, step) {
      const { scope } = context;
      if (!scope || !scopeSetupPlan(scope).some(item => item.id === step)) throw new WriteRejectedError("This scope needs no such setup.");
      const writer = context.writer();
      const saved = await writer.send(async () => parseScopedResourceBinding((await putScopedResourceBindingApiV1AdminScopesResourceBindingsPut({ ...writer.request(), body: { provider_id: context.options.providerId, resource_type: "sub_agent", resource_id: id, ...scopeBinding(scope, step) } })).data));
      // The row this repository holds follows what was saved, so a list that cannot be refreshed still shows the truth.
      if (context.effective) context.effective = { ...context.effective, resource_bindings: [...context.effective.resource_bindings.filter(binding => !(binding.resource_type === "sub_agent" && binding.resource_id === id && sameScope(binding, saved))), saved] };
      const row = context.handles.get(id)?.row, now = scoped(id);
      if (row && now) Object.assign(row, now);
    },
    async createdScopeSetup(id, signal) {
      const effective = await context.effectiveConfig(signal);signal.throwIfAborted();
      context.effective = effective;
      const row = context.handles.get(id)?.row, now = scoped(id);
      if (row && now) Object.assign(row, now);
      return scopeSetupDone(context.scope, effective.resource_bindings, id);
    },
    async knownAgent(id) { const row = context.handles.get(id)?.row;return row ? { ...row } : null; },
    async creationModels(signal) { const models = await context.models(signal);signal.throwIfAborted();return models; },
    async creationCatalog(kind, signal) {
      const request = context.core(signal);
      const options = { ...request(), query: context.listOptions() };
      const rows: CreationChoice[] = kind === "skills" ? (await listCatalogSkillsApiV1SkillsGet(options)).data.map(row => parseSkill(row)).map(item => ({ id: item.id, label: item.name, description: item.description, available: item.available }))
        : kind === "artifacts" ? (await listArtifactTypesApiV1ArtifactTypesGet(options)).data.map(row => parseArtifactTypeSummary(row)).map(item => ({ id: item.id, label: item.label || item.name, description: item.description ?? "", available: item.available }))
          : kind === "tools" ? (await listCatalogToolsApiV1ToolsGet(options)).data.map(row => parseToolSummary(row)).map(item => ({ id: item.id, label: item.display_name || item.name, description: item.description ?? "", ...(item.group ? { group: item.group } : {}), available: item.available !== false }))
            : (await everyKnowledgeBase(request)).map(item => ({ id: item.id, label: item.name, description: item.description ?? "", available: item.available !== false }));
      signal.throwIfAborted();
      // Tools are grouped, so keep each group together; the catalog order is kept within a group.
      return kind === "tools" ? [...rows].sort((a, b) => (a.group ?? "￿").localeCompare(b.group ?? "￿")) : rows;
    },
    async creationGuardrails(signal) {
      const guardrails = (await listGuardrailsApiV1GuardrailsGet({ ...context.core(signal)(), query: context.listOptions() })).data.map(row => parseGuardrailSummary(row));signal.throwIfAborted();
      return guardrails.map(item => ({ id: item.id, label: item.name, description: item.description, available: item.available, tenantDefault: item.default_for_new_agent }));
    },
  };
}

// ---- The Create flow (P01, extended by P07) -------------------------------------------------------
// Framework-free so the page components only render outcomes. P07 adds scope setup through the
// registry's `createSetup` and recovery around these functions; it does not edit P01's components.
//
// The request sequence of one Create, in order:
//   reads    models, tenant default guardrails (when used), the specialists under the path agent
//   create   one `agents.subagents.create`; the returned ID is kept by the session
//   setup    each scene's `createSetup` steps, in scene order P01…P17; P07's scope writes are its own
//            and, P07 being the last creation scene, run after any step an earlier scene registers
//   finish   refresh the agents list and open the new agent's detail
// A retry after `create` answered resumes at the first unfinished setup step.
export type CreationResult =
  /**
   * Stopped before any request: nothing was sent and the draft is unchanged. `refresh` names a read
   * the page should repeat.
   */
  | { kind: "blocked"; message: string | null; refresh?: "guardrails" }
  /** The agent exists with this ID. */
  | { kind: "created"; id: string }
  /** Refused: nothing was created and the draft can be sent again. */
  | { kind: "rejected"; message: string }
  /** The request left without a definite answer; check before creating again. */
  | { kind: "uncertain"; message: string }
  /** Checked after an uncertain create: no such agent exists, so the draft is editable again. */
  | { kind: "absent"; message: string }
  /**
   * Checked after an uncertain create and one or more matching agents appeared: none can be proven to
   * be ours (the answer that would say so was lost), so the user chooses. Nothing is closed until then.
   */
  | { kind: "ambiguous"; message: string; candidates: CreationSpecialist[] }
  /**
   * P07: the agent exists and its ID is known, but a setup step after the create did not finish. The
   * session is in its `setup` phase and says which steps are done, pending or unconfirmed; P07's
   * notice reads that. `message` is set only by `resumeCreationSetup`, when its own check failed.
   */
  | { kind: "setup"; message: string | null }
  /**
   * P07: a retry found that the created agent no longer exists (deleted since). Nothing was sent, and
   * the session has been closed: there is no setup left to finish.
   */
  | { kind: "gone"; message: string }
  /** The workspace changed (scope switch, closed session) while waiting; the result is dropped. */
  | { kind: "stale" };
export interface CreationFlow {
  session: CreationSession;
  repository: Pick<CreateRepository, "creationModels" | "creationGuardrails" | "creationSpecialists"> & Partial<Pick<CreateRepository, "setUpCreatedScope" | "createdScopeSetup">>;
  /** One create request merged from every scene, then every scene's setup (`scene.submitCreation`). */
  submit(): Promise<WriteOutcome<string>>;
  /** False once the session or scope this flow started in has been replaced. */
  current(): boolean;
  /** Whether the Knowledge Bases section is offered (P16's feature flag hides it). */
  knowledgeBases: boolean;
  /** The tenant default guardrail IDs the page shows; Create stops if the fresh read differs. Null when none were shown. */
  shownDefaults?: readonly string[] | null;
}
export const creationMessages = {
  modelsFailed: "Models couldn’t be loaded, so this agent can’t be created yet. Try again.",
  noModel: "No model is available in this workspace, so this agent can’t be created.",
  guardrailsFailed: "The tenant’s default guardrails couldn’t be loaded, so this agent can’t be created yet. Try again.",
  uncertain: "The agent may have been created, but the response didn’t confirm it. Check whether it was created before trying again.",
  checkFailed: "Couldn’t check whether the agent was created. Try again.",
  absent: "The agent wasn’t created. Your entries are still available.",
  ambiguous: "Couldn’t tell which agent, if any, was created. Choose the new agent below, or keep your draft if none of them is it.",
  oneCandidate: "An agent with this name and description appeared after your request, but someone else may have created it. Open it if it’s yours, or keep your draft.",
  defaultsChanged: "The tenant’s default guardrails changed. Review them on Guardrails and create again.",
  setupCheckFailed: "Couldn’t check what was set up. Nothing was sent. Try again.",
  gone: "The agent no longer exists, so there is no scope setup to finish.",
  setupUncheckable: "A setup step couldn’t be confirmed and can’t be checked from here. Leave it unfinished and review the agent.",
} as const;
const message = (error: unknown) => error instanceof Error ? error.message : "";
/** One sentence: capitalised, ending in a full stop. */
const sentence = (text: string) => { const value = text.trim();return value ? `${value[0].toUpperCase()}${value.slice(1)}${/[.!?…]$/.test(value) ? "" : "."}` : ""; };
/**
 * Why Core refused a request, as sentences. Core answers with `detail` as a string, or (request
 * validation, 422) as a list of `{ msg }`; the SDK keeps the parsed body on its error. Never raw JSON.
 */
export function refusalReason(error: unknown): string {
  const body = typeof error === "object" && error !== null ? (error as { body?: unknown }).body : null;
  const detail = typeof body === "object" && body !== null ? (body as { detail?: unknown }).detail : undefined;
  const parts = Array.isArray(detail) ? detail.map(item => typeof item === "string" ? item : typeof item === "object" && item !== null && typeof (item as { msg?: unknown }).msg === "string" ? (item as { msg: string }).msg.replace(/^Value error,\s*/i, "") : "")
    : [typeof detail === "string" ? detail : message(error)];
  return [...new Set(parts.map(sentence).filter(Boolean))].join(" ");
}
/** What kind of failure stopped a setup step, so the notice can say whether a retry can help. */
export type SetupFailureKind = "not-permitted" | "invalid" | "no-answer" | "other";
export interface SetupFailure { kind: SetupFailureKind; message: string }
/** The reason the last setup step did not finish, by class. Null when the last outcome is not a failed step. */
export function setupFailure(result: WriteOutcome<string> | null): SetupFailure | null {
  if (result?.status !== "partial") return null;
  if (result.cause === "unconfirmed") return { kind: "no-answer", message: "AgentFlow didn’t answer, so it isn’t known whether the step was saved. Retrying checks first." };
  const status = typeof result.error === "object" && result.error !== null ? (result.error as { status_code?: unknown }).status_code : undefined;
  if (status === 401 || status === 403) return { kind: "not-permitted", message: "You don’t have permission to change scope settings here. Retrying won’t work until your access changes." };
  const reason = refusalReason(result.error);
  if (typeof status === "number") return { kind: "invalid", message: `AgentFlow refused the step.${reason ? ` ${reason}` : ""} Retrying sends it again unchanged.` };
  return { kind: "other", message: reason || "The step couldn’t be sent." };
}
function outcome(result: WriteOutcome<string>): CreationResult {
  if (result.status === "confirmed") return { kind: "created", id: result.value };
  if (result.status === "rejected") return { kind: "rejected", message: `The agent wasn’t created. ${refusalReason(result.error)} Your entries are still available.`.replace(/\s+/g, " ") };
  // The create answered with an ID and a later step failed: unfinished setup, never "may have been created".
  if (result.status === "partial") return { kind: "setup", message: null };
  return { kind: "uncertain", message: creationMessages.uncertain };
}

// ---- P07: the operation stays with the context it started in ----------------------------------------
// The registry builds setup steps from the creation values and the scope alone, so the repository
// a create was started with is found again through a key kept in `create.resolved`. A scope switch
// replaces the workspace's repository; these steps still write through the original one, and only to its scope.
type SetupRepository = Pick<CreateRepository, "setUpCreatedScope">;
const setupOperations = new Map<string, SetupRepository>();
let operationCount = 0;
function bindOperation(repository: CreationFlow["repository"]): string | undefined {
  if (!repository.setUpCreatedScope) return undefined;
  const key = `create-${++operationCount}`;
  setupOperations.set(key, repository as SetupRepository);
  // A page makes few creates; old entries only matter while their session is still open.
  if (setupOperations.size > 50) setupOperations.delete(setupOperations.keys().next().value!);
  return key;
}
function releaseOperation(session: CreationSession) { const key = session.snapshot().values["create.resolved"]?.operation;if (key) setupOperations.delete(key); }
/**
 * P07's `createSetup`: the scope writes for a created agent, in order. Run in scene order after any
 * earlier scene's steps (a P06 step that needs the agent to exist would run before these).
 */
export function creationScopeSetup(input: { values: { "create.resolved"?: CreationResolved }; scope: ScopePath | null }): CreationSetupStep[] {
  const repository = setupOperations.get(input.values["create.resolved"]?.operation ?? "");
  return scopeSetupPlan(input.scope).map(step => ({ id: step.id, async run(createdId: string) {
    if (!repository) throw new WriteRejectedError("Scope setup can’t continue from here: the workspace it started in is gone.");
    await repository.setUpCreatedScope(createdId, step.id);
  } }));
}
const isScopeStep = (step: string): step is ScopeSetupStep => (scopeSetupSteps as readonly string[]).includes(step);
/**
 * Retry after a setup step failed (the session is in `setup` with a known ID). The create is never
 * sent again. A step whose answer never came is read first: applied, it is done and not sent again;
 * not applied, it is sent once. Then only the unfinished steps run.
 */
export async function resumeCreationSetup(flow: CreationFlow): Promise<CreationResult> {
  const { session } = flow, before = session.snapshot();
  if (!before.open || before.phase !== "setup" || before.busy || !before.createdId) return { kind: "stale" };
  // The agent may have been deleted since (from the list, or by someone else). A scope write for an
  // agent that is gone would leave a binding with nothing behind it, so the agent is looked for first.
  // If that read fails, nothing is sent either.
  let listed: CreationSpecialist[];
  try { listed = await flow.repository.creationSpecialists(new AbortController().signal, before.values["config.parents"]); }
  catch { return flow.current() ? { kind: "setup", message: creationMessages.setupCheckFailed } : { kind: "stale" }; }
  const still = session.snapshot();
  if (!flow.current() || still.phase !== "setup" || still.busy || still.createdId !== before.createdId) return { kind: "stale" };
  if (!listed.some(item => item.id === before.createdId)) { leaveCreationSetup(session);return { kind: "gone", message: creationMessages.gone }; }
  if (before.uncertainStep) {
    const step = before.uncertainStep;
    if (!isScopeStep(step) || !flow.repository.createdScopeSetup) return { kind: "setup", message: creationMessages.setupUncheckable };
    let done: ScopeSetupStep[];
    try { done = await flow.repository.createdScopeSetup(before.createdId, new AbortController().signal); }
    catch { return flow.current() ? { kind: "setup", message: creationMessages.setupCheckFailed } : { kind: "stale" }; }
    const now = session.snapshot();
    if (!flow.current() || now.phase !== "setup" || now.busy || now.uncertainStep !== step) return { kind: "stale" };
    session.reconcileStep(done.includes(step));
  }
  const result = await flow.submit();
  if (!flow.current()) return { kind: "stale" };
  if (result.status === "confirmed") releaseOperation(session);
  return outcome(result);
}
/**
 * Give up on unfinished setup: the agent is kept, nothing more is sent, nothing is retried and
 * creation closes. An unconfirmed step is left as it is; the next read of the agents list shows what was saved.
 */
export function leaveCreationSetup(session: CreationSession): string | null {
  const state = session.snapshot();
  if (state.phase !== "setup" || state.busy) return null;
  releaseOperation(session);
  if (state.uncertainStep) session.reconcileStep(false);
  return session.leaveSetup().createdId;
}
/**
 * Create the draft: read the model list and (with tenant defaults) the default guardrails afresh,
 * resolve Default to a concrete model, then send the one create request. Nothing is sent when a read
 * fails or no model can run. Every await re-checks `current()`, so a scope switch drops the result.
 */
export async function createFromDraft(flow: CreationFlow): Promise<CreationResult> {
  const { session } = flow, signal = new AbortController().signal;
  const opened = session.snapshot(), values = opened.values;
  if (!opened.open || opened.phase !== "idle" || opened.busy) return { kind: "stale" };
  const parents = values["config.parents"] ?? [];
  const useDefaults = Boolean((values["resources.guardrails"] ?? { useDefaults: true }).useDefaults);
  const [modelsResult, guardrailsResult, specialistsResult] = await Promise.allSettled([
    flow.repository.creationModels(signal),
    useDefaults ? flow.repository.creationGuardrails(signal) : Promise.resolve(null),
    flow.repository.creationSpecialists(signal, parents),
  ]);
  if (!flow.current()) return { kind: "stale" };
  if (modelsResult.status === "rejected") return { kind: "blocked", message: creationMessages.modelsFailed };
  const models: ModelInfo[] = modelsResult.value;
  let defaults: string[] | null = null;
  const model = resolveModel(String(values["config.model"] ?? ""), models);
  if (!model) return { kind: "blocked", message: creationMessages.noModel };
  if (useDefaults) {
    if (guardrailsResult.status === "rejected" || guardrailsResult.value === null) {
      return { kind: "blocked", message: creationMessages.guardrailsFailed };
    }
    defaults = guardrailsResult.value.filter(item => item.tenantDefault).map(item => item.id);
    // Never send defaults other than the ones the page showed.
    const shown = flow.shownDefaults;
    if (shown && (shown.length !== defaults.length || defaults.some(id => !shown.includes(id)))) return { kind: "blocked", message: creationMessages.defaultsChanged, refresh: "guardrails" };
  }
  // Every specialist under the main agent before the request, so a lost answer can be checked later.
  const before: string[] | null = specialistsResult.status === "fulfilled" ? specialistsResult.value.map(item => item.id) : null;
  const snapshot = session.snapshot();
  if (!snapshot.open || snapshot.phase !== "idle" || snapshot.busy) return { kind: "stale" };
  releaseOperation(session);
  session.change("create.resolved", { model, guardrailIds: defaults, knowledgeBases: flow.knowledgeBases, specialistsBefore: before, operation: bindOperation(flow.repository) });
  const result = await flow.submit();
  return flow.current() ? outcome(result) : { kind: "stale" };
}
/**
 * After an uncertain create: look for the agent. Found, the session takes its ID and finishes (any
 * setup steps run); absent, the draft becomes editable again. A failed look leaves it uncertain.
 */
export async function checkUncertainCreation(flow: CreationFlow, chosen?: string | null): Promise<CreationResult> {
  const { session } = flow, values = session.snapshot().values, identity = values["config.identity"];
  if (session.snapshot().phase !== "uncertain" || !identity) return { kind: "stale" };
  let found: string | null;
  if (chosen !== undefined) found = chosen;
  else {
    let rows: CreationSpecialist[];
    try { rows = await flow.repository.creationSpecialists(new AbortController().signal, values["config.parents"]); }
    catch { return flow.current() ? { kind: "uncertain", message: creationMessages.checkFailed } : { kind: "stale" }; }
    if (!flow.current() || session.snapshot().phase !== "uncertain") return { kind: "stale" };
    // Only a specialist under the main agent that was not there before the request, with the name and
    // description that were sent. Creation here is tenant-level, so scope cannot tell agents apart further.
    const before = values["create.resolved"]?.specialistsBefore ?? null;
    const matches = rows.filter(row => row.name === identity.name.trim() && row.description === identity.description.trim());
    const candidates = before ? matches.filter(row => !before.includes(row.id)) : matches;
    // A match is never taken as ours on its own: another admin may have created one in the meantime,
    // and the lost answer is the only thing that could have said which. The user confirms.
    if (candidates.length) return { kind: "ambiguous", message: candidates.length === 1 ? creationMessages.oneCandidate : creationMessages.ambiguous, candidates };
    found = null;
  }
  session.reconcile(found);
  if (!found) return { kind: "absent", message: creationMessages.absent };
  const result = await flow.submit();
  return flow.current() ? outcome(result) : { kind: "stale" };
}
/** What to do once the agent exists. The host refreshes its list and opens the new agent's detail. */
export interface CreatedHost {
  /** Resolve true when the agents list was read and lists the new agent. */
  refreshCatalog(): Promise<boolean>;
  /** Keep the created row in the list and detail even though the refresh failed. */
  retainCreated(id: string): Promise<void>;
  open(id: string): void;
}
/** Close the session, refresh the list (keeping the row if that fails) and open the detail. Resolves whether the list was refreshed. */
export async function finishCreated(session: CreationSession, id: string, host: CreatedHost): Promise<{ listRefreshed: boolean }> {
  const listRefreshed = await host.refreshCatalog().catch(() => false);
  if (!listRefreshed) await host.retainCreated(id);
  releaseOperation(session);
  session.cancel();
  host.open(id);
  return { listRefreshed };
}


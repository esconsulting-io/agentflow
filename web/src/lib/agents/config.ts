// Agent repository domain: saved detail, identity, model, reasoning, style and memory. Owner: P08, then P02 (see docs/workflows/scenes/README.md).
import { operations } from "./errors.ts";
import type { AgentUpdateFields, AgentUpdateFields as SubAgentUpdateFields } from "../responses/resources/agents.ts";
import type { ModelInfo } from "../responses/models.ts";
import type { ReasoningConfig } from "@es-agentflow/sdk";
import type { AgentConfig, AgentDetail } from "../agents.ts";
import type { AgentAppearance } from "../agent-icons.ts";
import { validateAgentConfig } from "../agents.ts";
import type { SdkAgentsContext } from "./sdk-context.ts";
import type { AgentFields, FieldEquivalence, SdkAgentConfig } from "./fields.ts";
import { unappliedFields } from "./fields.ts";
import { mappedConfig } from "./sdk-context.ts";
import { WriteRejectedError, WriteUnconfirmedError, confirmRead } from "./write-outcome.ts";
import { executable } from "./create.ts";
import { reasoningChoice, reasoningEfforts } from "./reasoning.ts";

export { effortLabel, reasoningEfforts } from "./reasoning.ts";

// ---- P02 drafts: identity, model, reasoning, style, memory and dispatch approval --------------------
/** "" means Default: for the model, resolved to a concrete ID when saved; for reasoning, no override. */
export interface ModelDraft { model: string; reasoning: string }
export interface StyleDraft { voice: string; style: string }
/** The two recall flags. Their own slice, so a save that lands them is not reported with one that did not land. */
export interface MemoryDraft { savedMemories: boolean; pastConversations: boolean }
/**
 * Temperature and the advanced model settings, as typed. "" means not set: the model's own default.
 * Kept as text so that what was typed is what is shown, and so a value that is not a number can be refused.
 */
export interface SamplingDraft { temperature: string; maxTokens: string; topP: string; frequencyPenalty: string; presencePenalty: string }
/** Independent fields reconcile independently when a model change clears another saved setting. */
export type SamplingSlices = { [Key in keyof SamplingDraft as `config.sampling.${Key}`]: string };
export interface SpecialistIdentityDraft { name: string }
/** Creation has no saved Config form, so verbosity sits with the other style settings there. */
export interface CreationStyleDraft extends StyleDraft, MemoryDraft { verbosity: string }
declare module "./drafts.ts" {
  interface EditDrafts extends SamplingSlices {
    "config.model": ModelDraft;
    "config.style": StyleDraft;
    "config.memory": MemoryDraft;
    "config.appearance": AgentAppearance;
    /** Specialists only. */
    "config.identity": SpecialistIdentityDraft;
    /** Dispatch approval (`require_approval`). Specialists only. */
    "config.approval": boolean;
  }
  interface CreationDrafts {
    /** "" is Default. The model itself is P01's `config.model`. */
    "config.reasoning": string;
    "config.style": CreationStyleDraft;
    "config.approval": boolean;
  }
}

// ---- Choices (SDK 2.2.23: VOICES, STYLES, VERBOSITIES, REASONING_EFFORTS) ----------------------------
export interface Choice { value: string; label: string }
const titled = (value: string) => value[0].toUpperCase() + value.slice(1);
export const voiceChoices: readonly Choice[] = ["default", "professional", "friendly", "candid", "quirky", "efficient", "nerdy", "cynical"].map(value => ({ value, label: titled(value) }));
export const styleChoices: readonly Choice[] = ["default", "balanced", "bullet-pointed", "narrative", "step-by-step"].map(value => ({ value, label: titled(value) }));
export const verbosityChoices: readonly Choice[] = [{ value: "low", label: "Concise" }, { value: "medium", label: "Balanced" }, { value: "high", label: "Detailed" }];
/** What a new agent starts with; these are sent, so what the form shows is what is created. */
export const creationStyleDefaults: CreationStyleDraft = { voice: "default", style: "default", verbosity: "medium", savedMemories: false, pastConversations: false };
/** The efforts a model supports: the choices creation offers beside Default. */
export const supportedEfforts = (model: ModelInfo | undefined): string[] => [...model?.supported_reasoning_efforts ?? []];

// ---- Model save preparation (catalog W06; reference: agent-model-save.ts) ----------------------------
export const modelMessages = {
  modelsFailed: "Models couldn’t be loaded, so the model settings can’t be saved. Try again.",
  noModel: "No model is available in this workspace. Enable a model before saving.",
  unavailable: "Choose an available model. The selected model isn’t available in this workspace.",
  unsupportedEffort: "This model doesn’t support the selected reasoning effort. Choose Default or a supported effort.",
  specialistName: "Enter a specialist name.",
} as const;
/**
 * Temperature and the advanced model settings (snc-spa: advancedAgentLlmFields.ts). `wire` is the
 * `llm_config` key. `sampling` settings depend on the model; maximum output tokens does not.
 */
export const samplingFields = [
  { key: "temperature", wire: "temperature", name: "p02.temperature", label: "Temperature", min: 0, max: 2, integer: false, sampling: true, invalid: "Enter a temperature from 0 to 2, or leave it blank to use the model’s default." },
  { key: "maxTokens", wire: "max_tokens", name: "p02.maxTokens", label: "Maximum output tokens", min: 1, max: null, integer: true, sampling: false, invalid: "Enter a whole number of 1 or more for maximum output tokens, or leave it blank." },
  { key: "topP", wire: "top_p", name: "p02.topP", label: "Top P", min: 0, max: 1, integer: false, sampling: true, invalid: "Enter a top P from 0 to 1, or leave it blank." },
  { key: "frequencyPenalty", wire: "frequency_penalty", name: "p02.frequencyPenalty", label: "Frequency penalty", min: -2, max: 2, integer: false, sampling: true, invalid: "Enter a frequency penalty from -2 to 2, or leave it blank." },
  { key: "presencePenalty", wire: "presence_penalty", name: "p02.presencePenalty", label: "Presence penalty", min: -2, max: 2, integer: false, sampling: true, invalid: "Enter a presence penalty from -2 to 2, or leave it blank." },
] as const;
export type SamplingKey = (typeof samplingFields)[number]["key"];
export const emptySampling: SamplingDraft = { temperature: "", maxTokens: "", topP: "", frequencyPenalty: "", presencePenalty: "" };
export const samplingSlice = <Key extends SamplingKey>(key: Key): `config.sampling.${Key}` => `config.sampling.${key}`;
/** The form and payload use one value record; the session retains a separate draft for each setting. */
export function samplingValues(slices: Partial<SamplingSlices>): SamplingDraft {
  return Object.fromEntries(samplingFields.map(field => [field.key, slices[samplingSlice(field.key)] ?? emptySampling[field.key]])) as unknown as SamplingDraft;
}
/** The saved `llm_config` as the sampling draft: a number as text, anything else as not set. */
export function samplingDraft(llm: Record<string, unknown>): SamplingDraft {
  return Object.fromEntries(samplingFields.map(field => [field.key, typeof llm[field.wire] === "number" ? String(llm[field.wire]) : ""])) as unknown as SamplingDraft;
}
export function samplingSlices(llm: Record<string, unknown>): SamplingSlices {
  const values = samplingDraft(llm);
  return Object.fromEntries(samplingFields.map(field => [samplingSlice(field.key), values[field.key]])) as SamplingSlices;
}
export const unsupportedSampling = (label: string) => `This model doesn’t support ${label === "Top P" ? "top P" : label.toLowerCase()}. Clear it or choose another model.`;
/**
 * The `llm_config` keys to send for the sampling settings that changed: a number, or null to remove
 * a saved value. Throws ConfigFieldError, before anything is sent, for a value that is not a number
 * in range, or one the model (when known) does not support.
 */
export function samplingUpdate(draft: SamplingDraft, saved: SamplingDraft, model?: ModelInfo): Record<string, number | null> {
  const result: Record<string, number | null> = {};
  for (const field of samplingFields) {
    const text = draft[field.key].trim();
    if (text === saved[field.key].trim()) continue;
    if (!text) { result[field.wire] = null;continue; }
    const value = Number(text);
    if (!/^-?(\d+\.?\d*|\.\d+)$/.test(text) || !Number.isFinite(value) || value < field.min || field.max !== null && value > field.max || field.integer && !Number.isInteger(value)) throw new ConfigFieldError(field.key, field.invalid);
    if (field.sampling && model) {
      const supported = model.capabilities.supported_sampling_parameters ?? [];
      if (!supported.includes(field.wire) || field.wire === "top_p" && model.capabilities.supports_top_p === false) throw new ConfigFieldError(field.key, unsupportedSampling(field.label));
    }
    result[field.wire] = value;
  }
  return result;
}
/** Where each refusable Config field is: the save alert's "Go to" action opens that section and focuses the control. */
export const configFieldTargets = {
  model: { label: "Model", section: "config", selector: "[data-agent-model-picker] [data-acorn-model-menu-trigger]" },
  reasoning: { label: "Reasoning effort", section: "config", selector: '[data-agent-model-picker] [data-acorn-model-menu-trigger]' },
  specialistName: { label: "Specialist name", section: "config", selector: 'acorn-configuration-form [name="p02.specialistName"]' },
  temperature: { label: "Temperature", section: "config", selector: 'acorn-configuration-form [name="p02.temperature"]' },
  maxTokens: { label: "Maximum output tokens", section: "config", selector: 'acorn-configuration-form [name="p02.maxTokens"]' },
  topP: { label: "Top P", section: "config", selector: 'acorn-configuration-form [name="p02.topP"]' },
  frequencyPenalty: { label: "Frequency penalty", section: "config", selector: 'acorn-configuration-form [name="p02.frequencyPenalty"]' },
  presencePenalty: { label: "Presence penalty", section: "config", selector: 'acorn-configuration-form [name="p02.presencePenalty"]' },
} as const;
/** The Config form's own Name field: where a blank name is refused, and where the save alert's "Go to Name" leads. */
export const configNameTarget = { label: "Name", section: "config", selector: 'acorn-configuration-form [name="name"]' } as const;
/**
 * A Config value that cannot be saved. Nothing was sent. `field` is the control to correct,
 * `guidance` is the message shown on it and in the page's save alert, and `target` lets that alert
 * take the user to the control.
 */
export class ConfigFieldError extends WriteRejectedError {
  readonly field: keyof typeof configFieldTargets;
  readonly guidance: string;
  readonly target: { label: string; section: "config"; selector: string };
  constructor(field: keyof typeof configFieldTargets, message: string) { super(message);this.name = "ConfigFieldError";this.field = field;this.guidance = message;this.target = configFieldTargets[field]; }
}
/**
 * Default uses the first executable runtime model in workspace catalog order. The user approved
 * this policy on 2026-11-18; saved model-preference tiers are not part of this contract.
 * See PROJECT_PLAN.md, "Model Default requirement decision".
 */
export function resolveDefaultModel(models: readonly ModelInfo[]): string | null { return models.find(executable)?.id ?? null; }
const samplingParameters = ["temperature", "top_p", "frequency_penalty", "presence_penalty"] as const;
/**
 * The `llm_config` update to send when the model or the reasoning effort changed. `change.model`
 * of "" is Default and becomes a concrete ID. Throws ConfigFieldError before anything is sent when
 * the model cannot run or does not support the effort; the chosen model is never replaced.
 * Sampling values the saved config holds and the model does not support are reset with null.
 */
export function prepareModelUpdate(change: Record<string, unknown>, saved: Record<string, unknown>, models: readonly ModelInfo[]): Record<string, unknown> {
  const usable = models.filter(executable);
  if (!usable.length) throw new ConfigFieldError("model", modelMessages.noModel);
  const result = { ...change };
  let id = "model" in change ? String(change.model ?? "") : String(saved.model ?? "");
  if (!id) { id = resolveDefaultModel(models)!;result.model = id; }
  const model = usable.find(item => item.id === id);
  if (!model) throw new ConfigFieldError("model", modelMessages.unavailable);
  const reasoning = ("reasoning" in change ? change.reasoning : saved.reasoning) as ReasoningConfig | null | undefined;
  const effort = reasoningChoice(reasoning);
  if (reasoningEfforts.some(choice => choice === effort) && !supportedEfforts(model).includes(effort)) throw new ConfigFieldError("reasoning", modelMessages.unsupportedEffort);
  const supported = model.capabilities.supported_sampling_parameters ?? [];
  for (const parameter of samplingParameters) {
    const unsupported = !supported.includes(parameter) || parameter === "top_p" && model.capabilities.supports_top_p === false;
    if (unsupported && saved[parameter] !== undefined && saved[parameter] !== null && !(parameter in result)) result[parameter] = null;
  }
  return result;
}

export interface ConfigRepository {
  /** `refreshIdentity` also re-reads the agent's name, for a read that must show what an unconfirmed save changed. */
  detail(id: string, signal: AbortSignal, options?: { refreshIdentity?: boolean }): Promise<AgentDetail>;
  /**
   * `extra` adds SDK fields from other scenes to the same single PATCH (scene registry). They are
   * compared with the confirming read like `updateAgentFields` does.
   */
  saveConfig(id: string, config: AgentConfig, extra?: AgentFields, equivalent?: FieldEquivalence): Promise<AgentDetail>;
  /** The saved Config values `saveConfig` diffs against for this agent: the last detail read, confirmed save or adopted read. Null before the first read. */
  formBaseline(id: string): AgentConfig | null;
  /**
   * The workspace adopted a newer saved Config into the form (for example from the read an
   * Instructions save made). From now on `saveConfig` diffs against it, so there is one baseline:
   * whatever the form starts from.
   */
  adoptFormBaseline(id: string, config: AgentConfig): void;
  /** SDK: `models.list` — the runtime models the Model picker offers. A model that cannot run here is listed, not hidden. */
  configModels(signal: AbortSignal): Promise<ModelInfo[]>;
}
/** What `saveConfig` read back when the save was answered but the read does not show it: on WriteUnconfirmedError.observed. */
export interface ObservedConfig { config: SdkAgentConfig; detail: AgentDetail
}
/** Every operation of ConfigRepository. Keep it complete: the compiler rejects a missing name. */
export const configOperations = operations<ConfigRepository>()(["detail", "saveConfig", "formBaseline", "adoptFormBaseline", "configModels"]);
export function sdkConfig(context: SdkAgentsContext): ConfigRepository {
  /**
   * The saved Config values each agent's form starts from: a detail read, a confirmed save, or a
   * read the workspace adopted (`adoptFormBaseline`). A save compares the draft with these, not
   * with the cached config: other operations (an assignment or Instructions save) re-read the agent
   * in the background, and comparing with a read the form never took would send fields the user
   * never touched, overwriting another writer's change with the stale value still shown in the
   * form (config.agents.edit.background-refresh).
   */
  const formBaselines = new Map<string, AgentConfig>();
  return {
    async detail(id, signal, options) { const value = context.handle(id);const result = await context.readDetail(context.client(signal), value, options?.refreshIdentity === true, undefined, signal);signal.throwIfAborted();formBaselines.set(id, { ...result.config });return result; },
    formBaseline(id) { const saved = formBaselines.get(id);return saved ? { ...saved } : null; },
    adoptFormBaseline(id, config) { formBaselines.set(id, { ...config }); },
    async configModels(signal) { const models = await context.models(signal);signal.throwIfAborted();return models; },
    async saveConfig(id, config, extra = {}, equivalent) {
      const value = context.handle(id, true), error = validateAgentConfig(config);if (error) throw new Error(error);
      if (!value.config) throw new Error("Reload this agent before saving.");
      const old = formBaselines.get(id) ?? mappedConfig(value.config, value.row.name), writer = context.writer(), sdk = writer.sdk;
      // Of the form's own draft, only name, description and verbosity are saved from here. Its model,
      // reasoning, approval and memory strings are read-only projections of fields P02's slices own
      // (they arrive in `extra`). Diffing them too gave one setting two sources, and a stale string
      // in the draft then overwrote a value the slice had just saved.
      const fields: AgentUpdateFields & SubAgentUpdateFields = { ...extra };
      for (const key of ["description", "verbosity"] as const) if (key in extra) throw new Error(`Another scene set ${key}, which the Config form already saves.`);
      if (config.description !== old.description) fields.description = config.description.trim();
      if (config.verbosity !== old.verbosity) { const verbosity = { Concise: "low", Balanced: "medium", Detailed: "high" } as const;if (!(config.verbosity in verbosity)) throw new Error("Invalid response verbosity.");fields.verbosity = verbosity[config.verbosity as keyof typeof verbosity]; }
      if (typeof fields.name === "string") { fields.name = fields.name.trim();if (!fields.name) throw new ConfigFieldError("specialistName", modelMessages.specialistName); }
      // Reads that prepare the request. A failure here is before any write: nothing was saved.
      const prepare = async <T>(read: () => Promise<T>, message: string, field?: "model"): Promise<T> => { try { return await read(); } catch (error) { throw field ? new ConfigFieldError(field, message) : new WriteRejectedError(message, { cause: error }); } };
      const llm = fields.llm_config as Record<string, unknown> | undefined;
      const needsModels = Boolean(llm && ("model" in llm || "reasoning" in llm));
      const [latestMemory, models] = await Promise.all([
        fields.memory_policy
          ? prepare(() => context.agentDetail(value.id), "The saved memory settings couldn’t be read, so they weren’t changed. Try again.")
          : Promise.resolve(null),
        needsModels
          ? prepare(() => context.models(), modelMessages.modelsFailed, "model")
          : Promise.resolve(null),
      ]);
      if (fields.memory_policy && latestMemory) {
        fields.memory_policy = { ...latestMemory.memory_policy, ...fields.memory_policy };
      }
      if (llm && models) {
        const savedLlm = value.config.llm_config as Record<string, unknown>;
        fields.llm_config = prepareModelUpdate(llm, savedLlm, models) as typeof fields.llm_config;
      }
      // Display-name overrides take precedence over a specialist's label in Core.
      // Two writes at most. Once one is accepted, any later failure leaves saved state that this
      // call could not confirm, so it is reported as unconfirmed rather than as a clean rejection.
      let accepted = false;
      try {
        if (config.name.trim() !== old.name) { await writer.send(() => sdk.agents.update(id, { display_name_override: config.name.trim() }));accepted = true; }
        if (Object.keys(fields).length) { await writer.send(() => context.update(writer, value, fields));accepted = true; }
      } catch (error) {
        if (accepted) throw new WriteUnconfirmedError("Part of this change was saved. Reload this agent before retrying.", { cause: error });
        throw error;
      }
      const read = <T>(operation: () => Promise<T>) => accepted ? confirmRead(operation, "Changes could not be confirmed. Reload this agent before retrying.") : operation();
      const resourceKeys = [
        ["tool_ids", "tools"],
        ["skill_ids", "skills"],
        ["artifact_type_ids", "artifacts"],
        ["knowledge_base_ids", "knowledge-bases"],
        ["guardrail_ids", "guardrails"],
      ] as const;
      const confirmSections = resourceKeys.filter(([key]) => key in fields).map(([, section]) => section);
      const confirmed = await read(() => context.readDetail(sdk, value, true, confirmSections));
      // Whatever the outcome below, the form now starts from this read.
      formBaselines.set(id, { ...confirmed.config });
      const expected = { ...config, name: config.name.trim(), description: config.description.trim() };
      if ((["name", "description", "verbosity"] as const).some(key => old[key] !== expected[key] && confirmed.config[key] !== expected[key])) throw new WriteUnconfirmedError("Changes could not be confirmed. Reload this agent before retrying.", { observed: value.config ? { config: value.config, detail: confirmed } satisfies ObservedConfig : undefined });
      // Compared as sent: with Default resolved and the complete memory policy.
      const sent = Object.fromEntries(Object.keys(extra).map(key => [key, (fields as Record<string, unknown>)[key]]));
      const missing = value.config ? unappliedFields(sent, value.config as unknown as Record<string, unknown>, equivalent) : [];
      if (missing.length) throw new WriteUnconfirmedError(`The save was answered, but these fields are not shown as saved: ${missing.join(", ")}.`, { observed: { config: value.config!, detail: confirmed } satisfies ObservedConfig });
      return confirmed;
    },
  };
}

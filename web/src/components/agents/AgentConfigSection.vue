<script setup lang="ts">
// The Config form's own fields (name, description, verbosity) are the workspace draft `modelValue`;
// P02's fields (specialist name, icon, model, reasoning, approval, voice, style, recall) are edit-session
// slices; other scenes add groups and fields through the registry's `configForm` seam.
// Config is one native form. Scene sections join it; their dialog editors own separate forms.
import { computed, nextTick, onScopeDispose, ref, shallowRef, watch } from "vue";
import { AcornConfigurationForm, AcornForm, AcornInlineAlert, AcornStack } from "@es-agentflow/acorn-ui-vue";
import type { AcornConfigurationFormRef, ConfigurationChangeDetail, ConfigurationFormConfiguration } from "@es-agentflow/acorn-ui-vue";
import { AcornText } from "../AcornTypography";
import AgentModelPicker from "./AgentModelPicker.vue";
import SettingsConfigurationGroups from "../settings/SettingsConfigurationGroups.vue";
import SettingsSection from "../settings/SettingsSection.vue";
import type { AgentConfig, AgentDetail } from "../../lib/agents";
import { ConfigFieldError, modelMessages, reasoningEfforts, replyModeChoices, samplingFields, samplingSlice, samplingValues, styleChoices, supportedEfforts, voiceChoices } from "../../lib/agents/config";
import type { AgentAppearance } from "../../lib/agent-icons";
import { createBusyHold } from "../../lib/agents/delete";
import AgentIconField from "./AgentIconField.vue";
import { reasoningChoiceLabel } from "../../lib/agents/reasoning";
import type { MemoryDraft, ModelDraft, SamplingDraft, SamplingSlices, SpecialistIdentityDraft, StyleDraft } from "../../lib/agents/config";
import { executable } from "../../lib/agents/create";
import { useModelRead } from "./create/P02Models";
import { SaveRefusedError, composeConfigForm } from "../../lib/agents/scenes/registry";
import { useAgentScene, useSessionSnapshot } from "./scene-context";
import P02ModelFields from "./create/P02ModelFields.vue";
import ReadOnlyModelField from "./ReadOnlyModelField.vue";
import { formatModelName } from "../../lib/model-display";
import P14RelationshipsSection from "./edit/P14RelationshipsSection.vue";
import P17DeleteSection from "./edit/P17DeleteSection.vue";

const props = defineProps<{
  detail: AgentDetail;
  modelValue: AgentConfig;
  editing: boolean;
  error: string | null;
  busy: boolean;
}>();

const emit = defineEmits<{ "update:modelValue": [value: AgentConfig] }>();
type Fields = ConfigurationFormConfiguration["fields"];
type Groups = NonNullable<ConfigurationFormConfiguration["groups"]>;
type Values = Record<string, string | boolean>;
const identityForm = ref<InstanceType<typeof SettingsConfigurationGroups> | null>(null), temperatureForm = ref<AcornConfigurationFormRef | null>(null), contributedForm = ref<InstanceType<typeof SettingsConfigurationGroups> | null>(null), settingsForm = ref<InstanceType<typeof SettingsConfigurationGroups> | null>(null);
const scene = useAgentScene(), session = useSessionSnapshot(scene.edit);
const editable = computed(() => scene.workspace.canEdit.value);
function beginEditing(event?: Event) {
  if (!editable.value || props.busy) return;
  if (event) {
    const target = event.target instanceof Element ? event.target.closest<HTMLInputElement>('input, textarea, select, [data-acorn-select-trigger], [data-acorn-combobox-control]') : null;
    if (!target || target.readOnly || target.matches(':disabled, [aria-readonly="true"]') || target.closest('[data-agent-relationships], [data-agent-icon]')) return;
  }
  // The native control can emit before Vue's next flush; its slice owner enters the same session now.
  scene.beginConfigEditing();
}
function beginKeyboardEditing(event: KeyboardEvent) {
  if (!["Tab", "Escape", "Shift", "Control", "Alt", "Meta"].includes(event.key)) beginEditing(event);
}
let restoringSavedConfig = false;
watch(() => scene.workspace.configResetVersion.value, async () => {
  restoringSavedConfig = true;
  configuration.value = createConfiguration();
  await nextTick();
  restoringSavedConfig = false;
});
// The Name input belongs to this form: the host focuses it through this getter instead of a page-wide selector (Fix A).
onScopeDispose(scene.workspace.registerControl("nameField", () => identityForm.value?.element?.querySelector<HTMLElement>('[name="name"]') ?? null));
const sliceValues = (pick: "draft" | "baseline") => Object.fromEntries(Object.entries(session.value.slices as Record<string, { status: string; draft: unknown; baseline: unknown }>).filter(([, state]) => state.status === "ready").map(([slice, state]) => [slice, state[pick]]));
// Only contributions whose slices are loaded take part: a field never shows before its value exists.
let contributed = composeConfigForm(scene.scenes, "edit", Object.keys(sliceValues("draft")));

/** P02's own settings are shown once their slices are loaded (a saved SDK agent). */
const own = computed(() => { const ready = sliceValues("draft");return "config.model" in ready && "config.style" in ready && "config.memory" in ready; });
const specialist = computed(() => { const ready = sliceValues("draft");return "config.identity" in ready && "config.approval" in ready; });
/**
 * A live agent whose P02 slices did not load. Model, reasoning, approval and memory are saved only
 * through those slices, so their original controls are shown read-only: an edit there would be dropped.
 */
const sliceless = computed(() => scene.repository.value.mode === "live" && !own.value);
const modelDraft = computed(() => (sliceValues("draft")["config.model"] ?? { model: "", reasoning: "" }) as ModelDraft);
const savedModelDraft = computed(() => sliceValues("baseline")["config.model"] as ModelDraft | undefined);

function choices(key: keyof AgentConfig, fallback: string[]): { value: string; label: string }[] {
  const value = props.modelValue[key];
  const available = props.detail.configChoices?.[key] ?? fallback;
  return [...new Set([value, props.detail.config[key], ...available])].map(option => ({ value: option, label: option }));
}
const modelIdentity = (value: string) => value === "Default" || value === "Workspace default" ? undefined : value.trim() || undefined;
const previewModels = computed(() => choices("model", ["Default", "Fast model", "Reasoning model"]).map(choice => ({ ...choice, label: choice.label || "Default", model: modelIdentity(choice.value) })));
const temperatureField = samplingFields[0], advancedFields = samplingFields.slice(1);
const samplingHelp: Record<string, string> = {
  temperature: "From 0 to 2. Lower values give more focused replies. Blank uses the model’s default.",
  maxTokens: "The longest reply the model may write. Blank uses the model’s default.",
  topP: "From 0 to 1. Blank uses the model’s default.",
  frequencyPenalty: "From -2 to 2. Blank uses the model’s default.",
  presencePenalty: "From -2 to 2. Blank uses the model’s default.",
};
const samplingField = (field: (typeof samplingFields)[number], group?: string) => ({ key: field.name, ...(group ? { group } : {}), kind: "text", width: "small", label: field.label, helpText: samplingHelp[field.key], emptyValue: "Model default", placeholder: "Model default", maxLength: 12 }) as const;
/** The workspace draft's display strings for settings that P02's slices own. */
const projections = ["model", "reasoning", "approval", "memory"] as const;
const appearance = computed(() => sliceValues("draft")["config.appearance"] as AgentAppearance | undefined);
const savedAppearance = computed(() => sliceValues("baseline")["config.appearance"] as AgentAppearance | undefined);
const iconHold = createBusyHold({ get: () => scene.workspace.busy.value, set: value => { scene.workspace.busy.value = value; } });
onScopeDispose(iconHold.release);
function changeAppearance(next: AgentAppearance) {
  if (!appearance.value || !scene.beginConfigEditing()) return;
  scene.edit.value.change("config.appearance", next);
}
/** P02's field values, from its slices. */
function ownValues(pick: "draft" | "baseline"): { identity: Values; temperature: Values; settings: Values } {
  const slices = sliceValues(pick), style = slices["config.style"] as StyleDraft, memory = slices["config.memory"] as MemoryDraft, identity = slices["config.identity"] as SpecialistIdentityDraft | undefined;
  const sampling = samplingValues(slices as Partial<SamplingSlices>);
  return {
    identity: specialist.value && identity ? { "p02.specialistName": identity.name } : {},
    temperature: { [temperatureField.name]: sampling.temperature },
    settings: { ...(style.replyMode ? { "p02.replyMode": style.replyMode } : {}), "p02.voice": style.voice, "p02.style": style.style, "p02.savedMemories": memory.savedMemories, "p02.pastConversations": memory.pastConversations, ...Object.fromEntries(advancedFields.map(field => [field.name, sampling[field.key]])), ...(specialist.value ? { "p02.requireApproval": slices["config.approval"] === true } : {}) },
  };
}
const descriptionField = { key: "description", group: "identity", kind: "multiline", fieldLayout: "vertical", label: "Description", placeholder: "Describe what this agent helps with.", helpText: "Summarize this agent’s role. It appears in the Agents list and is searchable.", emptyValue: "No description" } as const;
const verbosityField = () => ({ key: "verbosity", group: "response", kind: "select", label: "Verbosity", helpText: "How long replies are, from Concise to Detailed.", options: choices("verbosity", ["Concise", "Balanced", "Detailed"]) }) as const;

/** The original Config form, for preview data: one form with the workspace draft's own seven fields. */
function legacyConfiguration(): ConfigurationFormConfiguration {
  const groups: Groups = [
    { key: "identity", label: "Identity" },
    { key: "behavior", label: "Model and behavior" },
    { key: "response", label: "Response and memory" },
  ];
  let fields: Fields = [
    { key: "name", group: "identity", kind: "text", label: "Name", placeholder: "e.g. Customer Support", helpText: "Shown when people choose this agent.", required: true, maxLength: 120 },
    descriptionField,
    { key: "approval", group: "behavior", kind: "select", label: "Approval policy", helpText: "When this agent’s actions wait for someone to approve them.", options: choices("approval", ["Ask when required", "Always ask", "Never ask"]) },
    verbosityField(),
    { key: "memory", group: "response", kind: "select", label: "Memory", helpText: "Whether earlier conversations are recalled automatically.", options: choices("memory", ["Use workspace defaults", "Enabled", "Disabled"]) },
  ];
  if (sliceless.value) fields = fields.filter(field => !(projections as readonly string[]).includes(field.key));
  if (!contributed.fields.length) return { groups, fields, values: { ...props.modelValue }, defaults: { ...props.detail.config } };
  return { groups: [...groups, ...contributed.groups], fields: [...fields, ...contributed.fields as unknown as Fields], values: { ...props.modelValue, ...contributed.values(sliceValues("draft")) }, defaults: { ...props.detail.config, ...contributed.values(sliceValues("baseline")) } };
}
/** Name, specialist name, icon and description. A contributed field that names the identity group joins it. */
function identityConfiguration(): ConfigurationFormConfiguration {
  const values = ownValues("draft").identity, defaults = ownValues("baseline").identity;
  const groups: Groups = [{ key: "identity", label: "Identity" }];
  const fields: Fields = [
    { key: "name", group: "identity", kind: "text", label: "Name", placeholder: "e.g. Customer Support", helpText: "Shown when people choose this agent.", required: true, maxLength: 120 },
    descriptionField,
    ...(specialist.value ? [
      { key: "p02.specialistName", group: "identity", kind: "text", label: "Specialist name", placeholder: "e.g. Billing Specialist", required: true, helpText: "Other agents use this name to hand work to this specialist. Renaming it keeps the same agent." },
    ] as Fields : []),
    ...contributed.fields.filter(field => field.group === "identity") as unknown as Fields,
  ];
  const keys = fields.map(field => field.key), pick = (all: Values) => Object.fromEntries(Object.entries(all).filter(([key]) => keys.includes(key)));
  return { groups, fields, values: pick({ ...props.modelValue, ...contributed.values(sliceValues("draft")), ...values }), defaults: pick({ ...props.detail.config, ...contributed.values(sliceValues("baseline")), ...defaults }) };
}
function temperatureConfiguration(): ConfigurationFormConfiguration {
  return {
    fields: [samplingField(temperatureField)],
    values: ownValues("draft").temperature,
    defaults: ownValues("baseline").temperature,
  };
}
/** Every other scene's groups and fields (response format), after the model settings. Null when no scene contributes any. */
function contributedConfiguration(): ConfigurationFormConfiguration | null {
  const fields = contributed.fields.filter(field => field.group !== "identity") as unknown as Fields;
  if (!fields.length) return null;
  const groups: Groups = [
    ...contributed.groups,
    // A contribution may still name the form's earlier "behavior" group; it gets a group rather than none.
    ...(contributed.fields.some(field => field.group === "behavior") && !contributed.groups.some(group => group.key === "behavior") ? [{ key: "behavior", label: "Behavior" }] : []),
  ];
  const keys = fields.map(field => field.key), pick = (all: Values) => Object.fromEntries(Object.entries(all).filter(([key]) => keys.includes(key)));
  return { groups, fields, values: pick({ ...props.modelValue, ...contributed.values(sliceValues("draft")) }), defaults: pick({ ...props.detail.config, ...contributed.values(sliceValues("baseline")) }) };
}
/** Dispatch approval, response style and memory, and the advanced model settings. */
function settingsConfiguration(): ConfigurationFormConfiguration {
  const values = ownValues("draft").settings, defaults = ownValues("baseline").settings;
  const groups: Groups = [
    ...(specialist.value ? [{ key: "delegation", label: "Delegation" }] : []),
    { key: "response", label: "Response style and memory" },
    { key: "advanced", label: "Advanced model settings" },
  ];
  const fields: Fields = [
    ...(specialist.value ? [{ key: "p02.requireApproval", group: "delegation", kind: "boolean", label: "Requires approval", helpText: "Ask for approval before another agent hands work to this specialist. Approval for individual tools is set on Tools." }] as Fields : []),
    ...(values["p02.replyMode"] !== undefined ? [{
      key: "p02.replyMode", group: "response", kind: "select", label: "Reply behavior",
      helpText: "Applies to every chat. Respond when relevant lets the agent stay silent, even when asked directly.",
      options: replyModeChoices,
    }] as Fields : []),
    { key: "p02.voice", group: "response", kind: "select", label: "Voice", helpText: "The personality replies are written in.", options: voiceChoices },
    { key: "p02.style", group: "response", kind: "select", label: "Style", helpText: "How replies are laid out, such as bullet points or steps.", options: styleChoices },
    verbosityField(),
    { key: "p02.savedMemories", group: "response", kind: "boolean", label: "Auto-recall saved memories", helpText: "Adds relevant saved memories to each conversation." },
    { key: "p02.pastConversations", group: "response", kind: "boolean", label: "Auto-recall past conversations", helpText: "Adds relevant excerpts from earlier conversations." },
    ...advancedFields.map(field => samplingField(field, "advanced")) as unknown as Fields,
  ];
  const keys = fields.map(field => field.key), pick = (all: Values) => Object.fromEntries(Object.entries(all).filter(([key]) => keys.includes(key)));
  return { groups, fields, values: pick({ ...props.modelValue, ...values }), defaults: pick({ ...props.detail.config, ...defaults }) };
}
/** The saved model, reasoning, approval and memory of a live agent whose slices did not load: shown, never edited. */
function savedOnlyConfiguration(): ConfigurationFormConfiguration {
  const keys = ["reasoning", "approval", "memory"] as const;
  const saved = Object.fromEntries(keys.map(key => [key, props.detail.config[key]]));
  const labels = { reasoning: "Reasoning effort", approval: "Approval policy", memory: "Memory" } as const;
  return {
    groups: [{ key: "saved", label: "Model and behavior" }],
    fields: keys.map(key => ({ key, group: "saved", kind: "text", label: labels[key] })) as Fields, values: saved, defaults: saved,
  };
}
function createConfiguration() {
  contributed = composeConfigForm(scene.scenes, "edit", Object.keys(sliceValues("draft")));
  return own.value ? { identity: identityConfiguration(), temperature: temperatureConfiguration(), contributed: contributedConfiguration(), settings: settingsConfiguration(), saved: null } : { identity: legacyConfiguration(), temperature: null, contributed: null, settings: null, saved: sliceless.value ? savedOnlyConfiguration() : null };
}

// Rehydrate on mount, on a detail read and when saved slice values arrive, never while typing:
// a draft change alters no baseline, so the controls are not replaced under the user.
const configuration = shallowRef(createConfiguration());
const savedState = computed(() => JSON.stringify(Object.entries(session.value.slices as Record<string, { status: string; baseline: unknown }>).map(([slice, state]) => [slice, state.status, state.status === "ready" ? state.baseline : null])));
watch([() => props.detail, savedState], () => { configuration.value = createConfiguration(); });

// The workspace draft also carries model, reasoning, approval and memory as display strings. P02's
// slices own those settings, so the strings only ever mirror the saved detail: a stale one must never
// look like an edit (it once overwrote a value a slice had just saved).
const aligned = (value: AgentConfig): AgentConfig => own.value || sliceless.value ? { ...value, ...Object.fromEntries(projections.map(key => [key, props.detail.config[key]])) } as AgentConfig : value;
// Not during a save: the foundation copies this draft into the session's `config.base` slice only
// between saves. A change made while one runs (here, or the workspace taking a saved value) leaves that
// copy stale, and a stale copy reads as an unsaved edit no control can undo. So once the save is over,
// a copy that differs in these strings is handed the draft again.
watch([() => props.detail.config, own, sliceless, () => props.busy], () => {
  if (props.busy) return;
  const next = aligned(props.modelValue), copy = (session.value.slices as Record<string, { status: string; draft: unknown } | undefined>)["config.base"];
  const stale = (own.value || sliceless.value) && copy?.status === "ready" && projections.some(key => (copy.draft as AgentConfig)[key] !== next[key]);
  if (stale || projections.some(key => next[key] !== props.modelValue[key])) emit("update:modelValue", { ...next });
}, { immediate: true });

/**
 * A value the last save refused, shown on its field until that value changes. Kept for the workspace
 * scope, not for this mount: Save can be refused while another section is in view, and this section
 * is mounted again when the user comes to fix the value. A refusal is recorded once, with the draft it
 * refused, so coming back after the value was changed does not mark the corrected field again.
 */
const refusal = scene.state("p02.refusal", () => ({ outcome: null as unknown, value: null as { field: ConfigFieldError["field"]; message: string; draft: string } | null }));
const refused = ref(refusal.value.value);
/** What a refusal of `field` depends on: it stands until that changes, whatever else is edited (review F4). An effort is refused for its pairing with the model. */
const samplingKeys = samplingFields.map(field => field.key) as readonly string[];
const samplingNow = () => samplingValues(sliceValues("draft") as Partial<SamplingSlices>);
const refusable = (field: ConfigFieldError["field"]) => JSON.stringify(field === "specialistName" ? (sliceValues("draft")["config.identity"] as SpecialistIdentityDraft | undefined)?.name ?? null : samplingKeys.includes(field) ? [samplingNow()[field as keyof SamplingDraft], modelDraft.value.model] : modelDraft.value);
watch(() => session.value.lastOutcome, outcome => {
  // Refused by P02's pre-save check (the typed error is the refusal's cause) or by `saveConfig` itself.
  const raised = outcome && outcome.status !== "confirmed" ? outcome.error : null, error = raised instanceof SaveRefusedError ? raised.cause : raised;
  if (refusal.value.outcome !== outcome) Object.assign(refusal.value, { outcome, value: error instanceof ConfigFieldError ? { field: error.field, message: error.message, draft: refusable(error.field) } : null });
  refused.value = refusal.value.value;
  // A confirmed save may have normalised what was typed (trailing spaces): show what was saved.
  if (outcome?.status === "confirmed") configuration.value = createConfiguration();
}, { immediate: true });
const refusedNow = computed(() => refused.value && refused.value.draft === refusable(refused.value.field) ? refused.value : null);
// The refused value was changed: its cause is gone, so the page's alert about it goes too instead of
// standing until the next Save (Fix A). Only the alert of this refusal: any later save message is another outcome.
watch(refusedNow, (now, before) => {
  if (now || !before || !refused.value || scene.workspace.busy.value) return;
  const outcome = session.value.lastOutcome;
  if (outcome?.status !== "rejected") return;
  scene.workspace.saveError.value = null;scene.workspace.saveErrorTarget.value = null;
});
/**
 * After a save that landed only part of what was sent, the P02 fields whose change is still unsaved
 * are marked, until one of them is edited or the next save. The baselines are then what was read
 * back, so a field is unsaved exactly when its draft differs from its baseline.
 */
const notSavedMessage = "Not saved. Save again to retry.";
const ownDrafts = () => JSON.stringify(own.value ? [modelDraft.value, appearance.value, ownValues("draft"), baseKeys.map(key => props.modelValue[key])] : null);
/** The Config form's own fields: saved from the workspace draft, not from a slice. */
const baseKeys = ["name", "description", "verbosity"] as const;
function unsavedKeys(): string[] {
  if (!own.value) return [];
  const draft = ownValues("draft"), saved = ownValues("baseline"), keys: string[] = baseKeys.filter(key => String(props.modelValue[key]).trim() !== String(props.detail.config[key]).trim());
  for (const part of ["identity", "temperature", "settings"] as const) for (const key of Object.keys(draft[part])) if (draft[part][key] !== saved[part][key]) keys.push(key);
  const savedModel = savedModelDraft.value;
  if (JSON.stringify(appearance.value) !== JSON.stringify(savedAppearance.value)) keys.push("config.appearance");
  if (modelDraft.value.model !== savedModel?.model || modelDraft.value.reasoning !== savedModel?.reasoning) keys.push("model");
  return keys;
}
/**
 * Kept for the workspace scope like the refusal above, not for this mount (review F6): the marks are still
 * there after leaving Config and coming back, and a Save pressed from another section is marked when the
 * user arrives. Recorded once per outcome, with the drafts it was about.
 */
const partial = scene.state("p02.partlySaved", () => ({ outcome: null as unknown, value: null as { keys: string[]; draft: string } | null }));
const partlySaved = ref(partial.value.value);
watch(() => session.value.lastOutcome, async outcome => {
  if (partial.value.outcome === outcome) { partlySaved.value = partial.value.value;return; }
  Object.assign(partial.value, { outcome, value: null });partlySaved.value = null;
  // Only when Config itself was saved in part. When the whole of Config was not saved (an earlier section
  // was, and Config was refused or unconfirmed) every change here is equally unsaved: the page's alert
  // says so, and marking some fields and not others would mislead (Fix A).
  if (outcome?.status !== "partial" || outcome.within?.domain !== "config") return;
  // The session commits what was read back before it reports; the form is read after that has rendered.
  await nextTick();
  if (partial.value.outcome !== outcome) return;
  partial.value.value = partlySaved.value = { keys: unsavedKeys(), draft: ownDrafts() };
}, { immediate: true });
const notSaved = computed(() => partlySaved.value && partlySaved.value.draft === ownDrafts() ? partlySaved.value.keys : []);
const marks = (keys: string[]) => Object.fromEntries(notSaved.value.filter(key => keys.includes(key)).map(key => [key, notSavedMessage]));
// The effort list is fixed, so a model that lacks the chosen effort is flagged as soon as the two
// are paired, before Save refuses it. Only a model known to run here can be judged.
const { store: modelRead } = useModelRead(scene);
const effortMismatch = computed(() => {
  const model = modelRead.value.items.find(item => item.id === modelDraft.value.model && executable(item));
  return props.editing && model !== undefined && reasoningEfforts.some(effort => effort === modelDraft.value.reasoning) && !supportedEfforts(model).includes(modelDraft.value.reasoning);
});
const modelError = computed(() => {
  if (refusedNow.value?.field === "model" || refusedNow.value?.field === "reasoning") return refusedNow.value.message;
  if (effortMismatch.value) return modelMessages.unsupportedEffort;
  return notSaved.value.includes("model") ? notSavedMessage : undefined;
});
const temperatureErrors = computed<Readonly<Record<string, string>>>(() => {
  void props.busy;void samplingNow().temperature;
  return refusedNow.value?.field === "temperature"
    ? { [temperatureField.name]: refusedNow.value.message }
    : marks([temperatureField.name]);
});
const settingsErrors = computed<Readonly<Record<string, string>>>(() => {
  void props.busy;void JSON.stringify(samplingNow());
  const errors: Record<string, string> = marks(["p02.replyMode", "p02.voice", "p02.style", "verbosity", "p02.savedMemories", "p02.pastConversations", "p02.requireApproval", ...advancedFields.map(field => field.name)]);
  const field = advancedFields.find(item => item.key === refusedNow.value?.field);
  if (field && refusedNow.value) errors[field.name] = refusedNow.value.message;
  return errors;
});
const fieldErrors = computed<Readonly<Record<string, string>>>(() => {
  void props.busy;
  const errors: Record<string, string> = marks(["p02.specialistName", "name", "description"]);
  if (props.error) errors.name = props.error;
  if (refusedNow.value?.field === "specialistName") errors["p02.specialistName"] = refusedNow.value.message;
  return errors;
});

/** Every generated group's current values: a change event carries only its own form's. */
const formValues = (): Values => ({ ...identityForm.value?.values(), ...temperatureForm.value?.element?.values, ...contributedForm.value?.values(), ...settingsForm.value?.values() });
function change(event: ConfigurationChangeDetail) {
  if (restoringSavedConfig || props.busy || session.value.busy) return;
  const all = { ...props.modelValue, ...formValues(), ...event.values } as Values;
  const next = aligned(Object.fromEntries(Object.keys(props.modelValue).map(key => [key, all[key]])) as unknown as AgentConfig);
  if ((Object.keys(next) as (keyof AgentConfig)[]).some(key => next[key] !== props.modelValue[key])) emit("update:modelValue", next);
  if (!session.value.editing) return;
  // Only a loaded slice can take a change; one still loading or unavailable keeps the form usable.
  const ready = sliceValues("draft"), edit = scene.edit.value;
  if (own.value) {
    const style = ready["config.style"] as StyleDraft, nextStyle: StyleDraft = { voice: String(all["p02.voice"] ?? style.voice), style: String(all["p02.style"] ?? style.style), replyMode: (all["p02.replyMode"] ?? style.replyMode) as StyleDraft["replyMode"] };
    if (JSON.stringify(nextStyle) !== JSON.stringify(style)) edit.change("config.style", nextStyle);
    const memory = ready["config.memory"] as MemoryDraft, nextMemory: MemoryDraft = { savedMemories: (all["p02.savedMemories"] ?? memory.savedMemories) === true, pastConversations: (all["p02.pastConversations"] ?? memory.pastConversations) === true };
    if (JSON.stringify(nextMemory) !== JSON.stringify(memory)) edit.change("config.memory", nextMemory);
    for (const field of samplingFields) {
      const slice = samplingSlice(field.key);
      if (!(slice in ready)) continue;
      const value = String(all[field.name] ?? ready[slice]);
      if (value !== ready[slice]) edit.change(slice, value);
    }
    if (specialist.value) {
      const identity = ready["config.identity"] as SpecialistIdentityDraft, nextIdentity = { name: String(all["p02.specialistName"] ?? identity.name) };
      if (JSON.stringify(nextIdentity) !== JSON.stringify(identity)) edit.change("config.identity", nextIdentity);
      const approval = (all["p02.requireApproval"] ?? ready["config.approval"]) === true;
      if (approval !== ready["config.approval"]) edit.change("config.approval", approval);
    }
  }
  if (contributed.fields.length) for (const [slice, value] of Object.entries(contributed.change(all, ready))) if (slice in ready) edit.change(slice as never, value as never);
}
const previewEfforts = computed(() => choices("reasoning", ["Low", "Medium", "High"])
  .map(choice => ({ ...choice, label: choice.label || reasoningChoiceLabel("") })));
function changePreviewModel({ model, reasoning }: ModelDraft): boolean {
  if (restoringSavedConfig || props.busy || !scene.beginConfigEditing()) return false;
  change({ values: { model, reasoning }, dirty: model !== props.detail.config.model || reasoning !== props.detail.config.reasoning });
  return true;
}
function changeModel(value: ModelDraft): boolean {
  if (restoringSavedConfig || props.busy || !scene.beginConfigEditing()) return false;
  scene.edit.value.change("config.model", value);
  return true;
}
// Leaving Edit (after a save, a cancel or a discard): the groups start again from what the drafts
// now hold, which is the saved state. The rebuild waits for the session to finish its own discard.
function recoverNameFocus() {
  const active = document.activeElement;
  // Disabled controls can hand focus to the split layout. Preserve a user's move to another
  // usable control, while recovering focus lost to that noninteractive container.
  if (active instanceof HTMLElement && active !== document.body && active.matches("a[href], button:enabled, input:enabled, select:enabled, textarea:enabled, summary, [contenteditable], [tabindex]:not([tabindex='-1'])")) return;
  identityForm.value?.element?.querySelector<HTMLElement>('[name="name"]')?.focus({ preventScroll: true });
}
watch(() => props.editing, async (editing, wasEditing) => {
  if (!wasEditing || editing) return;
  await nextTick();
  configuration.value = createConfiguration();
  await nextTick();
  recoverNameFocus();
});
</script>

<template>
    <AcornForm layout="horizontal" control-size="md" class="settings-editor-form" @keydown.capture="beginKeyboardEditing" @pointerdown.capture="beginEditing" @input.capture="beginEditing">
      <form data-acorn-settings-widths id="agent-config-form" @submit.prevent><AcornStack class="agent-config-sections-all">
        <fieldset :disabled="busy" class="agent-form-fields agent-config-sections">
          <legend class="sr-only">Agent configuration</legend>
          <SettingsConfigurationGroups
            ref="identityForm"
            :configuration="configuration.identity"
            :mode="editable ? 'edit' : 'display'" layout="sectioned"
            :field-errors="fieldErrors"
            @configuration-change="change"
          >
            <template #before-fields="{ groupKey }">
              <template v-if="!own && !sliceless && groupKey === 'behavior'">
                <AgentModelPicker v-if="editable" :models="previewModels" :model="modelValue.model"
                  :efforts="previewEfforts" :reasoning="modelValue.reasoning" :disabled="busy" :request-change="changePreviewModel" />
                <ReadOnlyModelField v-else label="Model and reasoning"
                  :model-label="`${detail.config.model ? formatModelName(detail.config.model) : 'Default'} · ${detail.config.reasoning || 'Default'} reasoning`" />
              </template>
            </template>
            <template #after-fields="{ groupKey }">
              <AgentIconField v-if="groupKey === 'identity' && appearance" :key="detail.id"
                :value="appearance" :saved-icon="savedAppearance?.icon" :disabled="busy" :readonly="!editable"
                :error="notSaved.includes('config.appearance') ? notSavedMessage : undefined"
                @busy="$event ? iconHold.take() : iconHold.release()"
                @change="changeAppearance" @library-change="scene.noteImmediateSave('Tenant icons')" />
            </template>
          </SettingsConfigurationGroups>

          <SettingsConfigurationGroups v-if="configuration.saved" :configuration="configuration.saved" mode="display">
            <template #before-fields>
              <AcornInlineAlert tone="warning">
                <div data-acorn-inline-alert-message><AcornText size="sm"><p>These settings couldn’t be loaded for editing. Reload the page to change them.</p></AcornText></div>
              </AcornInlineAlert>
              <ReadOnlyModelField :model-label="detail.config.model ? formatModelName(detail.config.model) : '—'" />
            </template>
          </SettingsConfigurationGroups>
        </fieldset>

    <!-- P14 owns this section: saved parents and children, and the parent choices while editing. -->
    <P14RelationshipsSection :detail="detail" :editing="editing && !scene.workspace.inlineConfigSession.value" />

        <fieldset v-if="own && configuration.settings && configuration.temperature" id="agent-config-model-form" :disabled="busy" class="agent-form-fields agent-config-sections">
          <legend class="sr-only">Model settings</legend>
          <SettingsSection variant="card" title="Model settings" :heading-level="3" heading-id="p02-model-heading">
            <div data-acorn-settings-rows>
            <P02ModelFields :value="modelDraft" :saved-reasoning="savedModelDraft?.reasoning ?? ''"
              :editing="editable" :disabled="busy" :error="modelError" :request-change="changeModel" />
            <AcornConfigurationForm
              ref="temperatureForm"
              :configuration="configuration.temperature"
              :mode="editable ? 'edit' : 'display'" layout="sectioned"
              :field-errors="temperatureErrors"
              @configuration-change="change"
            />
            </div>
          </SettingsSection>

          <SettingsConfigurationGroups
            v-if="configuration.contributed"
            ref="contributedForm"
            :configuration="configuration.contributed"
            :mode="editable ? 'edit' : 'display'" layout="sectioned"
            @configuration-change="change"
          />
        </fieldset>

    <!-- Config sections other scenes render themselves (AgentsWorkspace fills this): after the model settings, before dispatch approval. -->
    <!-- The hidden marker takes no space and no gap; it shows where the slot is while no scene renders anything in it. -->
    <span hidden data-config-scene-units></span>
    <slot name="scene-units" />

        <fieldset v-if="own && configuration.settings" id="agent-config-settings-form" :disabled="busy" class="agent-form-fields agent-config-sections">
          <legend class="sr-only">Approval, response style and advanced model settings</legend>
          <SettingsConfigurationGroups
            ref="settingsForm"
            :configuration="configuration.settings"
            :mode="editable ? 'edit' : 'display'" layout="sectioned"
            :field-errors="settingsErrors"
            @configuration-change="change"
          />
        </fieldset>

    <!-- Scene sections that close the page (starting prompts). -->
    <slot name="scene-units-end" />

    <AcornStack class="agent-config-extra">
      <!-- P17 owns this section: Delete agent, its confirmation and what a delete left behind. -->
      <P17DeleteSection :detail="detail" />
    </AcornStack>
    </AcornStack></form></AcornForm>
</template>

<style scoped>
.agent-config-sections { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--acorn-space-2xl); }
.agent-config-extra, .agent-config-sections-all { --acorn-stack-gap: var(--acorn-space-2xl); }
</style>

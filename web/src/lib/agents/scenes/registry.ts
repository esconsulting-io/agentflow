// The scene registry: how a scene contributes to shared operations from its OWN file
// (./pNN.ts) instead of editing a file another scene also needs. Foundation-owned.
//
// A scene definition file is plain TypeScript that the Node unit tests and the repository load.
// It imports only from src/lib (types from anywhere): never Vue, a .vue file, a component or a
// composable, and never a value from ../repository.ts. tests/agent-scene-registry.test.ts enforces this.
// The compositions are already wired into the app (./operations.ts and scene-context.ts), so a
// scene only declares its part here.
//
// A scene definition can contribute:
//   claims          optional shell chrome it has populated (see SceneClaim)
//   save            its part of an aggregate Save: fields merged into one Config PATCH, or a whole step,
//                   and optionally a `check` that can refuse the whole Save before anything is sent
//   hydrate         its draft slices from a freshly read saved config
//   createPayload   its fields of the single `subagents.create` call
//   createSetup     scope setup steps that run after the new agent's ID is known
//   permissions     catalog permissions it is responsible for (for example `create`)
//   configForm      groups and fields inside the Config form
import type { ScopePath } from "../../responses/resources/admin_scopes.ts";
import type { AgentCreateOptions as SubAgentCreateOptions } from "../../responses/resources/agents.ts";
import type { AgentCatalog, AgentDetail } from "../../agents.ts";
import type { CreationSetupStep } from "../creation-session.ts";
import { deepEqual } from "../draft.ts";
import { domainOf } from "../drafts.ts";
import type { CreationDrafts, EditDrafts } from "../drafts.ts";
import type { EditSaveStep } from "../edit-session.ts";
import type { AgentFields, FieldEquivalence, FieldsRepository, SdkAgentConfig } from "../fields.ts";
import { WriteRejectedError, outcomeOf } from "../write-outcome.ts";
import type { WriteOutcome } from "../write-outcome.ts";

type Slices<D> = { [K in keyof D]?: D[K] };
export type SceneClaim = "list-header-actions";

export interface SceneSaveInput<D = EditDrafts> { agentId: string; drafts: Slices<D>; baselines: Slices<D>; repository: FieldsRepository }
/** What a `check` returns to refuse a Save. */
export interface SaveRefusal {
  /** One or two sentences for the user: what is wrong and what to do. Shown where Save was pressed. */
  reason: string;
  /** The agent section the problem is on ("config", "instructions", …). Defaults to the contribution's own. */
  section?: string;
  /** The control to fix, for the save alert's "Go to <label>" action: `selector` is focused after `section` is opened. */
  target?: SaveTarget;
}
/** A control the save alert can take the user to (the same shape as P02's `ConfigFieldError.target`). */
export interface SaveTarget { label: string; section: string; selector: string }
/**
 * A Save that a scene's `check` refused. Nothing was sent in any domain. It is a rejection: the
 * drafts are kept and the same Save can be pressed again once the problem is fixed.
 */
export class SaveRefusedError extends WriteRejectedError {
  /** The user-facing reason, as the check gave it. */
  readonly reason: string;
  /** The agent section the problem is on. */
  readonly section: string;
  readonly scene: string;
  /** The control to fix, when the check named one (or threw an error that carries a `target`). */
  readonly target?: SaveTarget;
  constructor(refusal: { reason: string; section: string; scene: string; target?: SaveTarget }, options?: ErrorOptions) {
    super(refusal.reason, options);
    this.name = "SaveRefusedError";
    this.reason = refusal.reason;this.section = refusal.section;this.scene = refusal.scene;
    if (refusal.target) this.target = refusal.target;
  }
}
/**
 * A check that runs before ANY domain of a Save is sent (header Save, section Save, the leave
 * dialog's Save), for every contribution that has unsaved changes. Use it for a condition that
 * must stop the whole Save, not only this domain: with Instructions and Config both unsaved, a
 * problem found while composing Config would otherwise be found after Instructions was written.
 * Return nothing to pass, or a refusal with a reason for the user. It may be asynchronous; `signal`
 * is aborted when the check takes longer than `saveCheckTimeoutMs`, and the Save is then refused.
 * A throw also refuses the Save: a WriteRejectedError's message is used as the reason.
 */
export type SceneSaveCheck<D = EditDrafts> = (input: SceneSaveInput<D> & { signal: AbortSignal }) => void | SaveRefusal | Promise<void | SaveRefusal>;
export type SceneSaveContribution<D = EditDrafts> = { check?: SceneSaveCheck<D> } & (
  /**
   * Fields this scene adds to the domain's single update. Return {} when its slices are unchanged.
   * `equivalent` says when a saved value reflects a sent one, for fields the default rules
   * (`reflects` in ../fields.ts) would judge wrongly.
   */
  | { domain: string; kind: "fields"; /** The slices `fields` reads. It is called only when all of them are loaded, so it never sees a missing draft. When one is missing, none of its slices is saved, and a dirty one makes the Save report this domain as not saved. */ slices?: readonly string[]; fields(input: SceneSaveInput<D>): AgentFields | Promise<AgentFields>; equivalent?: FieldEquivalence }
  /**
   * The owner of a domain's write. `fields` holds what "fields" contributors added, for an owner
   * that sets `acceptsFields` and sends them in its own single request. The foundation registers
   * `default` owners for the existing Config form and instruction text; a scene's own step for
   * that domain replaces the default.
   */
  | { domain: string; kind: "step"; default?: boolean; acceptsFields?: boolean; run(input: SceneSaveInput<D> & { fields: AgentFields; equivalent: FieldEquivalence; /** Slices of contributors that could not take part. Never return them as confirmed: nothing was sent for them. */ unsentSlices: readonly string[]; /** This domain's slices from the config a confirming read returned, for the owner to resolve as confirmed. */ confirmedSlices(config: SdkAgentConfig): Slices<D> }): Promise<WriteOutcome<Slices<D>>> });

/** One group or field a scene adds inside the Config form (AcornConfigurationForm). Keys must be scene-prefixed. */
export interface SceneConfigFormContribution {
  /**
   * The draft slices these fields read and write. The fields are shown only while every one of
   * them is loaded, so a field never appears before its value does (or on an agent that has none).
   */
  slices: readonly string[];
  groups?: readonly { key: string; label: string; description?: string; collapsible?: boolean; expanded?: boolean }[];
  /** Fields in AcornConfigurationForm's own shape; `group` may name another scene's group. */
  fields: readonly ({ key: string; label: string; group?: string; helpText?: string } & Record<string, unknown>)[];
  /** Current values for those fields, from this scene's draft slices. */
  values(drafts: Record<string, unknown>): Record<string, string | boolean>;
  /** Fold changed form values back into this scene's draft slices. Return only the slices that changed. */
  change(values: Readonly<Record<string, string | boolean>>, drafts: Record<string, unknown>): Record<string, unknown>;
}
export interface AgentSceneDefinition {
  /** "P01" … "P17". */
  id: string;
  sliceLabels?: Readonly<Record<string, string>>;
  claims?: readonly SceneClaim[];
  save?: readonly SceneSaveContribution[];
  /** This scene's edit slices from a saved config. Called after every detail read (scene-context.ts) and every confirmed Config save. */
  hydrate?(config: SdkAgentConfig, agent: { id: string; specialist: boolean }): Slices<EditDrafts>;
  /** This scene's part of the create request, from the creation drafts. */
  createPayload?(values: Slices<CreationDrafts>): Partial<SubAgentCreateOptions>;
  createResolve?(input: { values: Slices<CreationDrafts>; repository: object; /** Aborted when the step takes longer than `createResolveTimeoutMs`; Create is then refused. */ signal: AbortSignal }): Promise<Slices<CreationDrafts>>;
  /**
   * This scene's edit slices in preview mode, where no SDK config exists. Without it a scene's
   * contributed fields would have no draft there. Preview saves are kept in memory for the session.
   */
  previewSlices?(agent: Pick<AgentDetail, "id" | "identity">): Slices<EditDrafts>;
  /** Scope setup steps for a created agent, run in scene order after the ID is known. Step IDs must be scene-prefixed. */
  createSetup?(createdId: string, input: { values: Slices<CreationDrafts>; scope: ScopePath | null }): readonly CreationSetupStep[];
  /** Catalog permissions this scene decides. Later scenes override earlier ones key by key. */
  permissions?(input: { scope: ScopePath | null; base: AgentCatalog["permissions"] }): Partial<AgentCatalog["permissions"]>;
  /** `context` is "edit" for a saved agent and "create" for a new one. */
  configForm?(context: "edit" | "create"): SceneConfigFormContribution | null;
}
export const defineAgentScene = (definition: AgentSceneDefinition) => definition;

/** Nested objects that two scenes may both add keys to. Everything else must have one contributor. */
const mergedObjects = new Set(["llm_config", "memory_policy", "tool_approval_overrides"]);
const appended = new Set(["block_mutations"]);
function mergeFields(target: Record<string, unknown>, source: Record<string, unknown>, owner: string, owners: Map<string, string>) {
  for (const [key, value] of Object.entries(source)) {
    if (value === undefined) continue;
    if (mergedObjects.has(key) && value !== null && typeof value === "object" && target[key] !== null && typeof target[key] === "object") {
      for (const inner of Object.keys(value)) {
        const path = `${key}.${inner}`;
        if (owners.has(path)) throw new Error(`Scenes ${owners.get(path)} and ${owner} both set ${path}.`);
        owners.set(path, owner);
      }
      target[key] = { ...(target[key] as object), ...value };continue;
    }
    if (appended.has(key) && Array.isArray(value) && Array.isArray(target[key])) { target[key] = [...target[key] as unknown[], ...value];continue; }
    if (key in target) throw new Error(`Scenes ${owners.get(key)} and ${owner} both set ${key}.`);
    target[key] = value;owners.set(key, owner);
    if (mergedObjects.has(key) && value !== null && typeof value === "object") for (const inner of Object.keys(value)) owners.set(`${key}.${inner}`, owner);
  }
}
/** The label a scene gave a slice, if any. */
export function sliceLabel(scenes: readonly AgentSceneDefinition[], slice: string): string | undefined {
  for (const scene of scenes) if (scene.sliceLabels?.[slice]) return scene.sliceLabels[slice];
  return undefined;
}
export function claimed(scenes: readonly AgentSceneDefinition[], claim: SceneClaim) { return scenes.some(scene => scene.claims?.includes(claim)); }

/** Every scene's edit slices for a saved config. */
/** Told about a scene whose `hydrate` threw. That scene's slices are left unloaded; every other scene is unaffected. */
export type HydrateProblem = (scene: string, error: unknown) => void;
const logHydrateProblem: HydrateProblem = (scene, error) => console.error(`Scene ${scene} could not read its settings from the saved configuration.`, error);
export function hydrateSlices(scenes: readonly AgentSceneDefinition[], config: SdkAgentConfig, agent: { id: string; specialist: boolean }, problem: HydrateProblem = logHydrateProblem): Slices<EditDrafts> {
  const slices: Record<string, unknown> = {};
  for (const scene of scenes) {
    let own: Record<string, unknown>;
    // One scene's mapping error must not take the agent's detail, or another scene's slices, down with it.
    try { own = (scene.hydrate?.(config, agent) ?? {}) as Record<string, unknown>; }
    catch (error) { problem(scene.id, error);continue; }
    for (const [slice, value] of Object.entries(own)) {
      // A second scene claiming a slice is a registration mistake: the first keeps it, and the mistake is reported.
      if (slice in slices) { problem(scene.id, new Error(`More than one scene hydrates the ${slice} slice.`));continue; }
      slices[slice] = value;
    }
  }
  return slices as Slices<EditDrafts>;
}
/**
 * The ordered steps of an aggregate Save, for `session.save(...)`. For each domain in `order`:
 * a single "step" contribution runs as is; "fields" contributions are merged into one
 * `updateAgentFields` call, and the confirmed config is mapped back through every scene's `hydrate`.
 */
export function composeSaveSteps(scenes: readonly AgentSceneDefinition[], input: { agentId: string; specialist: boolean; repository: FieldsRepository }, order: readonly string[]): EditSaveStep<EditDrafts>[] {
  return order.flatMap(domain => {
    const contributions = scenes.flatMap(scene => (scene.save ?? []).filter(item => item.domain === domain).map(item => ({ scene: scene.id, item })));
    if (!contributions.length) return [];
    const owners = domainOwners(contributions), fieldParts = contributions.filter(entry => entry.item.kind === "fields");
    // A registration mistake blocks this one domain and says why; every other domain still saves.
    if (owners.conflict) return [{ domain, blocked: new WriteRejectedError(owners.conflict), run: async () => ({ status: "rejected" as const, error: new WriteRejectedError(owners.conflict!) }) }];
    const equivalent: FieldEquivalence = (field, sent, saved) => { for (const { item } of fieldParts) if (item.kind === "fields") { const decided = item.equivalent?.(field, sent, saved);if (decided !== undefined) return decided; }return undefined; };
    const ownSlices = (config: SdkAgentConfig, drafts?: Slices<EditDrafts>) => {
      let unreadable = false;
      const read = Object.fromEntries(Object.entries(hydrateSlices(scenes, config, { id: input.agentId, specialist: input.specialist }, (scene, error) => { unreadable = true;console.error(`Scene ${scene} could not read its settings from the saved configuration.`, error); }) as Record<string, unknown>).filter(([slice]) => domainOf(slice) === domain));
      // A scene that cannot map the confirming read still had its fields sent and compared with that
      // read. Its drafts are what was saved, so they stand as confirmed instead of looking unsent.
      if (unreadable && drafts) for (const [slice, value] of Object.entries(drafts as Record<string, unknown>)) if (!(slice in read) && domainOf(slice) === domain) read[slice] = value;
      return read as Slices<EditDrafts>;
    };
    const run: EditSaveStep<EditDrafts>["run"] = async (drafts, baselines) => {
      const saveInput = { agentId: input.agentId, drafts, baselines, repository: input.repository };
      const fields: Record<string, unknown> = {}, fieldOwners = new Map<string, string>(), unsent = new Set<string>();
      try {
        for (const { scene, item } of fieldParts) {
          if (item.kind !== "fields") continue;
          // A contributor missing one of its slices cannot build its fields. Nothing of its is sent, so
          // nothing of its may be confirmed: its slices stay as they are and the session reports any dirty one.
          if (!(item.slices ?? []).every(slice => slice in drafts)) { for (const slice of item.slices ?? []) unsent.add(slice);continue; }
          mergeFields(fields, await item.fields(saveInput) as Record<string, unknown>, scene, fieldOwners);
        }
      }
      catch (error) { return { status: "rejected", error: new WriteRejectedError(error instanceof Error ? error.message : String(error), { cause: error }) }; }
      const owner = owners.step;
      const sentOnly = (slices: Slices<EditDrafts>) => Object.fromEntries(Object.entries(slices as Record<string, unknown>).filter(([slice]) => !unsent.has(slice))) as Slices<EditDrafts>;
      if (owner && owner.item.kind === "step") {
        const outcome = await owner.item.run({ ...saveInput, fields: fields as AgentFields, equivalent, unsentSlices: [...unsent], confirmedSlices: config => sentOnly(ownSlices(config, drafts)) });
        // Whatever the owner resolves, nothing is confirmed or adopted for a slice that was not sent.
        if (outcome.status === "confirmed") return { status: "confirmed", value: sentOnly(outcome.value) };
        return "observed" in outcome && outcome.observed ? { ...outcome, observed: sentOnly(outcome.observed as Slices<EditDrafts>) } : outcome;
      }
      if (!Object.keys(fields).length) return { status: "rejected", error: new WriteRejectedError(`No scene produced a change for the dirty ${domain} drafts.`) };
      // updateAgentFields compares the confirming read with what was sent. A save the server
      // normalised counts as confirmed; one it answered but did not apply comes back unconfirmed
      // with the config it read, which becomes the baseline so the user is never stuck retrying.
      const outcome = await outcomeOf(() => input.repository.updateAgentFields(input.agentId, fields as AgentFields, equivalent));
      // Only this domain's slices: the config also describes other domains, whose drafts are not ours to reset.
      if (outcome.status === "confirmed") return { status: "confirmed", value: sentOnly(ownSlices(outcome.value, drafts)) };
      if (outcome.status === "unconfirmed" && outcome.observed) return { ...outcome, observed: sentOnly(ownSlices(outcome.observed as SdkAgentConfig)) };
      return outcome;
    };
    return [{ domain, run }];
  });
}
type Contribution = { scene: string; item: SceneSaveContribution };
/** Who writes a domain: a scene's step replaces a foundation default; anything else with two writers is a conflict. */
function domainOwners(contributions: readonly Contribution[]): { step: Contribution | null; conflict: string | null } {
  const steps = contributions.filter(entry => entry.item.kind === "step"), own = steps.filter(entry => entry.item.kind === "step" && !entry.item.default);
  const chosen = own.length ? own : steps, step = chosen[0] ?? null, hasFields = contributions.some(entry => entry.item.kind === "fields");
  const names = [...new Set([...chosen, ...contributions.filter(entry => entry.item.kind === "fields")].map(entry => entry.scene))].join(", ");
  if (chosen.length > 1 || step && hasFields && !(step.item.kind === "step" && step.item.acceptsFields)) return { step: null, conflict: `The ${contributions[0].item.domain} save has more than one owner: ${names}.` };
  return { step, conflict: null };
}
/** Save domains with more than one owner, for a build-time check. Empty when the registry is sound. */
export function saveOwnershipConflicts(scenes: readonly AgentSceneDefinition[]): string[] {
  const domains = [...new Set(scenes.flatMap(scene => (scene.save ?? []).map(item => item.domain)))];
  return domains.flatMap(domain => {
    const conflict = domainOwners(scenes.flatMap(scene => (scene.save ?? []).filter(item => item.domain === domain).map(item => ({ scene: scene.id, item })))).conflict;
    return conflict ? [conflict] : [];
  });
}
/** Every scene's preview-mode slices. */
export function previewSlices(scenes: readonly AgentSceneDefinition[], agent: Pick<AgentDetail, "id" | "identity">, problem: HydrateProblem = logHydrateProblem): Slices<EditDrafts> {
  const slices: Record<string, unknown> = {};
  for (const scene of scenes) {
    let own: Record<string, unknown>;
    // As for `hydrate`: one scene's error costs only its own slices, and a slice has one owner.
    try { own = (scene.previewSlices?.(agent) ?? {}) as Record<string, unknown>; }
    catch (error) { problem(scene.id, error);continue; }
    for (const [slice, value] of Object.entries(own)) {
      if (slice in slices) { problem(scene.id, new Error(`More than one scene supplies the ${slice} preview slice.`));continue; }
      slices[slice] = value;
    }
  }
  return slices as Slices<EditDrafts>;
}
/** Runs `run` with a signal that is aborted after `timeoutMs`; a run that outlasts it rejects with a WriteRejectedError, since nothing was sent. */
async function bounded<T>(run: (signal: AbortSignal) => T | Promise<T>, timeoutMs: number, late: string): Promise<T> {
  const request = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const expired = new Promise<never>((_, reject) => { timer = setTimeout(() => { request.abort();reject(new WriteRejectedError(late)); }, timeoutMs); });
  try { return await Promise.race([Promise.resolve().then(() => run(request.signal)), expired]); }
  finally { clearTimeout(timer); }
}
export const saveCheckTimeoutMs = 15_000, createResolveTimeoutMs = 15_000;
const sectionOfDomain = (domain: string) => domain === "builder" ? "instructions" : domain;
/**
 * Every `check` of the contributions with unsaved changes in `domains`, in scene order. Resolves
 * the first refusal, or null when all pass. Call it before any step of the Save is run: nothing
 * has been sent while it runs, so a refusal means nothing was saved.
 * A `fields` contribution is checked when one of the slices it names is in `dirtySlices` (or, if
 * it names none, when its domain has one); a `step` contribution when its domain has one.
 */
export async function checkSave(scenes: readonly AgentSceneDefinition[], input: SceneSaveInput & { dirtySlices: readonly string[] }, domains: readonly string[], options: { timeoutMs?: number } = {}): Promise<SaveRefusedError | null> {
  const dirtyIn = (domain: string) => input.dirtySlices.some(slice => domainOf(slice) === domain);
  const candidates: Array<{ sceneId: string; section: string; check: NonNullable<SceneSaveContribution["check"]> }> = [];
  for (const scene of scenes) for (const item of scene.save ?? []) {
    if (!item.check || !domains.includes(item.domain)) continue;
    const own = item.kind === "fields" && item.slices?.length ? item.slices : null;
    if (own ? !own.some(slice => input.dirtySlices.includes(slice)) : !dirtyIn(item.domain)) continue;
    // Like `fields`, a check never sees a missing draft: a contribution whose slices are not all loaded cannot be sent, and the Save reports that itself.
    if (own && !own.every(slice => slice in input.drafts)) continue;
    candidates.push({ sceneId: scene.id, section: sectionOfDomain(item.domain), check: item.check });
  }
  if (!candidates.length) return null;
  const results = await Promise.all(candidates.map(async ({ sceneId, section, check }) => {
    try {
      const refusal = await bounded(signal => check({ agentId: input.agentId, drafts: input.drafts, baselines: input.baselines, repository: input.repository, signal }), options.timeoutMs ?? saveCheckTimeoutMs, "A check before saving didn’t finish, so nothing was saved. Try again.");
      if (refusal) return new SaveRefusedError({ reason: refusal.reason, section: refusal.section ?? section, scene: sceneId, target: refusal.target });
      return null;
    } catch (error) {
      const reason = error instanceof WriteRejectedError ? error.message : "A check before saving failed, so nothing was saved. Try again.";
      const target = (error as { target?: SaveTarget } | null)?.target;
      return new SaveRefusedError({ reason, section, scene: sceneId, target: target && typeof target.label === "string" && typeof target.selector === "string" ? target : undefined }, { cause: error });
    }
  }));
  return results.find((item): item is SaveRefusedError => item !== null) ?? null;
}
/** The dirty slices of a session snapshot, with their drafts and baselines, as `checkSave` takes them. */
export function saveCheckInput(slices: Readonly<Record<string, { status: string; draft?: unknown; baseline?: unknown } | undefined>>): { drafts: Slices<EditDrafts>; baselines: Slices<EditDrafts>; dirtySlices: string[] } {
  const ready = Object.entries(slices).filter(([, state]) => state?.status === "ready");
  return { drafts: Object.fromEntries(ready.map(([slice, state]) => [slice, state!.draft])) as Slices<EditDrafts>, baselines: Object.fromEntries(ready.map(([slice, state]) => [slice, state!.baseline])) as Slices<EditDrafts>, dirtySlices: ready.filter(([, state]) => !deepEqual(state!.draft, state!.baseline)).map(([slice]) => slice) };
}
/** The creation values with every scene's `createResolve` applied, in scene order. Runs before the create payload is composed. */
export async function resolveCreationValues(scenes: readonly AgentSceneDefinition[], values: Slices<CreationDrafts>, repository: object, options: { timeoutMs?: number } = {}): Promise<Slices<CreationDrafts>> {
  let resolved = values;
  for (const scene of scenes) {
    if (!scene.createResolve) continue;
    const current = resolved;
    resolved = { ...current, ...await bounded(signal => scene.createResolve!({ values: current, repository, signal }), options.timeoutMs ?? createResolveTimeoutMs, "A check before creating the agent didn’t finish, so nothing was created. Try again.") };
  }
  return resolved;
}
const requiredCreateKeys = ["name", "description", "knowledge_base_ids", "guardrail_ids"] as const;
/** The single create request, merged from every scene. Throws when a required field has no contributor. */
export function composeCreatePayload(scenes: readonly AgentSceneDefinition[], values: Slices<CreationDrafts>): SubAgentCreateOptions {
  const payload: Record<string, unknown> = {}, owners = new Map<string, string>();
  for (const scene of scenes) mergeFields(payload, (scene.createPayload?.(values) ?? {}) as Record<string, unknown>, scene.id, owners);
  const missing = requiredCreateKeys.filter(key => payload[key] === undefined);
  if (missing.length) throw new WriteRejectedError(`The create request is missing ${missing.join(", ")}: no scene's createPayload supplied ${missing.length > 1 ? "them" : "it"}.`);
  return payload as unknown as SubAgentCreateOptions;
}
/** Every scene's setup steps for a created agent, in scene order. */
export function composeCreateSetup(scenes: readonly AgentSceneDefinition[], createdId: string, input: { values: Slices<CreationDrafts>; scope: ScopePath | null }): CreationSetupStep[] {
  const steps = scenes.flatMap(scene => scene.createSetup?.(createdId, input) ?? []), ids = steps.map(step => step.id);
  const repeated = ids.find((id, index) => ids.indexOf(id) !== index);
  if (repeated) throw new WriteRejectedError(`More than one scene adds the setup step ${repeated}.`);
  return steps;
}
export function composePermissions(scenes: readonly AgentSceneDefinition[], scope: ScopePath | null, base: AgentCatalog["permissions"]): AgentCatalog["permissions"] {
  return scenes.reduce((result, scene) => ({ ...result, ...scene.permissions?.({ scope, base: result }) }), base);
}
/** Groups, fields, values and a change router for every scene's Config form contribution. */
export function composeConfigForm(scenes: readonly AgentSceneDefinition[], context: "edit" | "create", loaded?: readonly string[]) {
  // With `loaded`, a contribution takes part only when all of its slices are loaded.
  const parts = scenes.map(scene => ({ scene: scene.id, part: scene.configForm?.(context) ?? null })).filter((entry): entry is { scene: string; part: SceneConfigFormContribution } => entry.part !== null && (!loaded || entry.part.slices.every(slice => loaded.includes(slice))));
  const groups = parts.flatMap(entry => entry.part.groups ?? []), fields = parts.flatMap(entry => entry.part.fields);
  for (const list of [groups, fields]) { const keys = list.map(item => item.key);const repeated = keys.find((key, index) => keys.indexOf(key) !== index);if (repeated) throw new Error(`More than one scene adds the Config form key ${repeated}.`); }
  return {
    groups, fields,
    values: (drafts: Record<string, unknown>) => Object.assign({}, ...parts.map(entry => entry.part.values(drafts))) as Record<string, string | boolean>,
    change: (values: Readonly<Record<string, string | boolean>>, drafts: Record<string, unknown>) => Object.assign({}, ...parts.map(entry => entry.part.change(values, drafts))) as Record<string, unknown>,
  };
}

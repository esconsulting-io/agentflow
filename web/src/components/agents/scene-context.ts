// The contract between AgentsWorkspace.vue and the create/edit scene components.
// Foundation-owned: scene sessions read this context and never edit this file or AgentsWorkspace.vue.
import { computed, inject, nextTick, onScopeDispose, provide, reactive, ref, shallowRef, toRaw, watch } from "vue";
import type { ComputedRef, InjectionKey, ShallowRef } from "vue";
import type { AgentDetail, AgentSection, AgentsRepository } from "../../lib/agents";
import type { WorkspaceContext } from "../../lib/workspace-scope";
import { noSessionBridge } from "../../composables/useAgentsWorkspace";
import { tenantIconsKey } from "../../composables/tenant-icons";
import type { SessionBridge, useAgentsWorkspace } from "../../composables/useAgentsWorkspace";
import { createCreationSession } from "../../lib/agents/creation-session";
import type { CreationSession } from "../../lib/agents/creation-session";
import { createEditSession } from "../../lib/agents/edit-session";
import type { EditSession } from "../../lib/agents/edit-session";
import { agentScenes } from "../../lib/agents/scenes/index";
import { claimed, defineAgentScene, hydrateSlices, previewSlices, sliceLabel } from "../../lib/agents/scenes/registry";
import { deepEqual } from "../../lib/agents/draft";
import { domainOf } from "../../lib/agents/drafts";
import { reflects } from "../../lib/agents/fields";
import { WriteNotSentError, confirmed, outcomeOf } from "../../lib/agents/write-outcome";
import type { AgentConfig } from "../../lib/agents";
import type { ReadTicket } from "../../lib/agents/edit-session";
import type { SdkAgentConfig } from "../../lib/agents/fields";
import type { ObservedConfig } from "../../lib/agents/config";
import { hydrateEditSession, saveEditSession, submitCreation } from "../../lib/agents/scenes/operations";
import type { WriteOutcome } from "../../lib/agents/write-outcome";
import type { AgentSceneDefinition, SceneClaim } from "../../lib/agents/scenes/registry";

export type AgentSceneRegion =
  | "list-header" | "list"
  | "detail-header" | "detail-notices" | "detail-sidebar" | "detail-config" | "detail-instructions" | "detail-builder" | "detail-resources"
  | "companion-panel" | "leave-dialog" | "assignments-dialog" | "availability-dialog" | "overlays"
  | "create-submit";

export interface SceneCompanion {
  owner: string;
  /** Accessible name of the Panel and of the split's companion pane. */
  label: string;
  dismissLabel: string;
  /** Any data the owner needs: which resource, which block. */
  subject?: unknown;
  /** Focus returns here when the Panel closes. */
  returnFocus?: HTMLElement | null;
}
export interface AgentSceneLayout {
  /** True while the page body should use the MainContent `full-width` preset (editors such as Prompt Builder). Reset it when you hide the editor. */
  fullWidth: boolean;
  detail: {
    /** Sections left out of a saved agent's navigation, for example Knowledge Bases when the feature is off (P16). */
    hiddenSections: AgentSection[];
  };
}
export interface AgentSceneContext {
  /** The active repository. It is replaced when the workspace scope changes. */
  repository: ComputedRef<AgentsRepository>;
  activeContext: ComputedRef<WorkspaceContext>;
  /** Display name of the selected scope, or "Tenant". */
  scope: ComputedRef<string>;
  /** Route, catalog, selection, detail, resources, navigation and `registerLeaveGuard` of the existing workspace. */
  workspace: ReturnType<typeof useAgentsWorkspace>;
  /** Every scene definition (src/lib/agents/scenes/), for the registry's compose functions. */
  scenes: readonly AgentSceneDefinition[];
  claimed(claim: SceneClaim): boolean;
  /** One creation session per workspace scope. */
  creation: ShallowRef<CreationSession>;
  /**
   * One edit session, retargeted when the open agent or the scope changes. The foundation keeps
   * it in step with the workspace: after every detail read each scene's `hydrate` fills its
   * slices; Edit and Done start and stop it; the header Save, the leave dialog's Save and
   * `saveEdits()` run every scene's registered save contribution; discard resets it.
   */
  edit: ShallowRef<EditSession>;
  beginConfigEditing(): boolean;
  /** Save the session's dirty domains through the registered contributions. `only` limits it to some domains. */
  saveEdits(only?: readonly string[]): Promise<WriteOutcome<string[]>>;
  /** Scenes whose `hydrate` failed for the open agent. Their slices are not loaded, so their Config form fields are absent. */
  hydrationProblems: ShallowRef<readonly { scene: string; message: string }[]>;
  /** Create the agent: one request merged from every scene's `createPayload`, then every scene's `createSetup`. */
  submitCreation(): Promise<WriteOutcome<string>>;
  /**
   * Report that something was saved immediately during the current Edit, outside Save changes:
   * `scene.noteImmediateSave("Parent agents")`. `label` is a plural noun phrase. Cancel cannot undo
   * such a save, so its message then says "<labels> were already saved." instead of reading as if
   * everything was discarded. Ignored outside Edit; the labels are dropped when Edit ends. The
   * Cancel notice then carries them as `workspace.cancelNotice.value.saved`, so a scene can tell
   * that its own save was named without reading the message text.
   */
  noteImmediateSave(label: string): void;
  /** Page-shell settings a scene may change. Reset to defaults when the scope changes. */
  layout: AgentSceneLayout;
  companion: { current: ShallowRef<SceneCompanion | null>; open(companion: SceneCompanion): void; close(options?: { returnFocus?: boolean; /** Focused when the opener is gone (or `returnFocus` is false), once the layout has settled. */ fallback?: HTMLElement | null }): void };
  /**
   * State shared by every mount of one scene. The ref always holds the state for the current
   * workspace scope: when the scope changes, every mount sees the same fresh state. Read it
   * through `.value` each time rather than keeping the object.
   * Use a scene-prefixed key: `const remove = scene.state("p17.delete", () => reactive({ open: false }))`.
   */
  state<T>(key: string, create: () => T): ComputedRef<T>;
}
const key: InjectionKey<AgentSceneContext> = Symbol("agent-scenes");
/** Created by AgentsWorkspace before the composable, and filled in by provideAgentScenes. */
export function createSessionBridge(): SessionBridge { return noSessionBridge(); }
const defaultLayout = (): AgentSceneLayout => ({ fullWidth: false, detail: { hiddenSections: [] } });

/** Called once by AgentsWorkspace.vue. */
export function provideAgentScenes(source: { repository: () => AgentsRepository; activeContext: () => WorkspaceContext; workspace: ReturnType<typeof useAgentsWorkspace>; bridge: SessionBridge }): AgentSceneContext {
  const repository = computed(source.repository), activeContext = computed(source.activeContext);
  provide(tenantIconsKey, computed(() => repository.value.tenantIcons));
  const agentId = () => source.workspace.route.value.kind === "detail" ? source.workspace.route.value.agentId ?? "" : "";
  const creation = shallowRef(createCreationSession()), edit = shallowRef(createEditSession(agentId()));
  const layout = reactive(defaultLayout()), current = shallowRef<SceneCompanion | null>(null);
  // One store per workspace scope. `epoch` makes every `state()` ref re-read after a scope change.
  const epoch = ref(0);
  let states = new Map<string, unknown>();
  function close(options: { returnFocus?: boolean; fallback?: HTMLElement | null } = {}) {
    const opener = current.value?.returnFocus;
    current.value = null;
    // The opener, or the caller's fallback when the opener is gone (its row was removed while the Panel was open).
    const target = options.returnFocus !== false && opener?.isConnected ? opener : options.fallback?.isConnected ? options.fallback : null;
    if (!target) return;
    target.focus({ preventScroll: true });
    // Acorn SplitLayout, on leaving its split view, restores focus to the element that had it when the
    // split first opened. When another opener replaced the companion since, that is the wrong one, so
    // the latest opener is focused again once the layout has settled (unless something has opened since).
    // With the opener gone the layout has nothing to restore to and takes focus for itself a frame later, so that is undone too.
    void nextTick(() => {
      if (current.value || !target.isConnected) return;
      target.focus({ preventScroll: true });
      requestAnimationFrame(() => requestAnimationFrame(() => {
        const active = document.activeElement;
        if (!current.value && target.isConnected && (active === document.body || active?.localName === "acorn-split-layout")) target.focus({ preventScroll: true });
      }));
    });
  }
  // A new scope is a new workspace: nothing local may carry over.
  watch(repository, () => { states = new Map();previewSaved = new Map();epoch.value++;current.value = null;Object.assign(layout, defaultLayout());creation.value = createCreationSession();edit.value = createEditSession(agentId()); });
  watch(agentId, id => { current.value = null;layout.fullWidth = false;if (edit.value.agentId !== id) edit.value.retarget(id); });
  watch(() => source.workspace.route.value.kind, () => { layout.fullWidth = false; });
  // Like the existing details Panel, the scene companion belongs to the section it was opened from.
  watch([() => source.workspace.route.value.kind, () => source.workspace.route.value.section], () => { current.value = null; });

  // ---- The edit session carries the workspace's own read, Edit, Save and discard flow. ---------
  // The existing Config form and instruction text are two slices, mirrored from the composable's
  // drafts, and the foundation is the default owner of their save domains. A scene that registers
  // its own step for "config" or "instructions" replaces the default and receives these slices.
  const baseConfig = "config.base", baseText = "instructions.base";
  const configFieldLabels: Record<keyof AgentConfig, string> = { name: "Name", description: "Description", model: "Model", reasoning: "Reasoning effort", approval: "Approval policy", verbosity: "Verbosity", memory: "Memory" };
  const sessionState = useSessionSnapshot(edit);
  const live = () => repository.value.mode === "live";
  const loose = () => edit.value as unknown as EditSession<Record<string, unknown>>;
  /** Preview-mode values of contributed slices, kept for the session because preview data has nowhere to save them. */
  let previewSaved = new Map<string, Record<string, unknown>>();
  const configSlices = (config: SdkAgentConfig, id: string) => Object.fromEntries(Object.entries(hydrateSlices(agentScenes, config, { id, specialist: config.role === "sub_agent" }, (scene, error) => reportHydration(scene, error))).filter(([slice]) => slice.startsWith("config.")));
  const foundation = defineAgentScene({ id: "F00", save: [
    { domain: "instructions", kind: "step", default: true, async run({ agentId: id, drafts }) {
      const outcome = await outcomeOf(() => repository.value.saveInstructions(id, String((drafts as Record<string, unknown>)[baseText] ?? "")));
      // Answered, and the read shows other text: that read is the saved state the form now starts from.
      if (outcome.status === "unconfirmed" && outcome.observed) { const { detail } = outcome.observed as { detail: AgentDetail };source.workspace.acceptBaseline(detail);return { ...outcome, observed: { [baseText]: detail.instructions } as never }; }
      if (outcome.status !== "confirmed") return outcome;
      source.workspace.acceptSaved(outcome.value, "instructions");
      return confirmed({ [baseText]: outcome.value.instructions } as never);
    } },
    { domain: "config", kind: "step", default: true, acceptsFields: true, async run({ agentId: id, drafts, baselines, fields, equivalent, confirmedSlices }) {
      const values = drafts as Record<string, unknown>;
      // One request carries the Config form's own changes and every scene's contributed fields.
      const outcome = await outcomeOf(() => repository.value.saveConfig(id, values[baseConfig] as AgentConfig, fields, equivalent));
      // The same condition, whichever field was dirty: answered, and the read does not show the change.
      if (outcome.status === "unconfirmed" && outcome.observed) {
        const seen = outcome.observed as ObservedConfig, before = (baselines as Record<string, unknown>)[baseConfig] as AgentConfig, draft = values[baseConfig] as AgentConfig;
        source.workspace.acceptBaseline(seen.detail);
        const observed: Record<string, unknown> = { [baseConfig]: { ...seen.detail.config }, ...configSlices(seen.config, id) };
        // One Config save can be two requests (the name, then everything else), so part of it may have landed.
        const saved: string[] = [], unsaved: string[] = [];
        for (const key of Object.keys(draft) as (keyof AgentConfig)[]) if (String(draft[key]).trim() !== String(before[key]).trim()) (String(seen.detail.config[key]).trim() === String(draft[key]).trim() ? saved : unsaved).push(configFieldLabels[key]);
        for (const [slice, value] of Object.entries(values)) if (slice !== baseConfig && slice in observed && !deepEqual(value, (baselines as Record<string, unknown>)[slice])) (reflects(value, observed[slice]) ? saved : unsaved).push(slice);
        if (saved.length && unsaved.length) return { status: "partial", completed: [], failed: "config", remaining: [], cause: "unconfirmed", error: outcome.error, observed: observed as never, within: { domain: "config", saved, unsaved } };
        return { ...outcome, observed: observed as never };
      }
      if (outcome.status !== "confirmed") return outcome;
      source.workspace.acceptSaved(outcome.value, "config");
      const config = live() ? repository.value.cachedAgentConfig(id) : null;
      // Preview mode has no saved config: contributed drafts are confirmed as they are and kept in memory.
      // The registry drops any slice that was not sent from what this step resolves.
      const contributed = Object.fromEntries(Object.entries(config ? confirmedSlices(config) as Record<string, unknown> : values).filter(([slice]) => slice !== baseConfig));
      if (!config) previewSaved.set(id, { ...previewSaved.get(id), ...contributed });
      return confirmed({ [baseConfig]: outcome.value.config, ...contributed } as never);
    } },
  ] });
  const scenes = [foundation, ...agentScenes];
  const isSpecialist = (id: string) => { const config = live() ? repository.value.cachedAgentConfig(id) : null;return config !== null && config.role === "sub_agent"; };
  const sectionDomains = { config: ["config"], instructions: ["builder", "instructions"] } as const;
  function saveEdits(only?: readonly string[]) { return saveEditSession(edit.value, scenes, { specialist: isSpecialist(edit.value.agentId), repository: repository.value, only }); }
  /** Every slice a detail read describes: the two mirrored ones and each scene's. */
  function hydrateFrom(detail: AgentDetail, ticket: ReadTicket) {
    hydrationProblems.value = [];
    loose().hydrate(baseConfig, { ...toRaw(detail.config) }, ticket);loose().hydrate(baseText, detail.instructions, ticket);
    const config = live() ? repository.value.cachedAgentConfig(detail.id) : null;
    if (config) hydrateEditSession(edit.value, agentScenes, config, { id: detail.id, specialist: config.role === "sub_agent" }, ticket, reportHydration);
    else if (!live()) for (const [slice, value] of Object.entries({ ...previewSlices(agentScenes, detail, reportHydration), ...previewSaved.get(detail.id) })) loose().hydrate(slice, value, ticket);
  }
  /** Copy the composable's drafts into their slices. Runs on every draft change and again right before a save. */
  function mirrorDrafts() {
    const state = sessionState.value, slices = state.slices as Record<string, { status: string; draft: unknown } | undefined>;
    if (!state.editing || state.busy) return;
    // The config draft is a reactive proxy; the session stores plain data.
    const config = source.workspace.draftConfig.value, drafts = { [baseConfig]: config ? { ...toRaw(config) } : null, [baseText]: source.workspace.draftInstructions.value };
    for (const [slice, value] of Object.entries(drafts)) if (value !== null && slices[slice]?.status === "ready" && !deepEqual(slices[slice]!.draft, value)) loose().change(slice, value);
  }
  const hydrationProblems = shallowRef<readonly { scene: string; message: string }[]>([]);
  const reportHydration = (scene: string, error: unknown) => { console.error(`Scene ${scene} could not read its settings from the saved configuration.`, error);hydrationProblems.value = [...hydrationProblems.value, { scene, message: error instanceof Error ? error.message : String(error) }]; };
  let detailTicket: ReadTicket | null = null;
  source.bridge.readStarted = id => { if (edit.value.agentId !== id) edit.value.retarget(id);detailTicket = edit.value.beginRead(); };
  source.bridge.readFinished = detail => { if (detailTicket) hydrateFrom(detail, detailTicket);detailTicket = null; };
  watch(source.workspace.editing, editing => { if (editing) { edit.value.startEditing();mirrorDrafts(); } else edit.value.stopEditing({ discard: true }); }, { immediate: true });
  watch([source.workspace.draftConfig, source.workspace.draftInstructions], mirrorDrafts, { deep: true });
  // A domain whose save is still unconfirmed counts as unsaved: what the server holds there is not known yet.
  source.bridge.dirty = section => { const open = [...sessionState.value.dirtyDomains, ...sessionState.value.unreconciledDomains];return section ? sectionDomains[section].some(domain => open.includes(domain)) : open.length > 0; };
  /** Slices that still could not be sent right after their settings were reloaded. */
  const stuckSlices = shallowRef<readonly string[] | null>(null);
  const unreconciledSections = () => sessionState.value.unreconciledDomains;
  /**
   * Read the agent back and settle every slice from it. False when the read fails. Otherwise it
   * says whether the read shows what the unconfirmed save sent: all of it, part of it, or none.
   * It compares with what was sent, not with how the baseline moved, because a slice the user
   * has edited again keeps the read aside as `incoming`.
   */
  async function reconcile() {
    const id = edit.value.agentId, ticket = edit.value.beginRead();
    const before = edit.value.snapshot(), sent = Object.entries(before.unconfirmedSent as Record<string, unknown>);
    // The agent's name is read afresh too: a name the unconfirmed save changed is not in the catalog row.
    const read = await outcomeOf(() => repository.value.detail(id, new AbortController().signal, { refreshIdentity: true }));
    if (read.status !== "confirmed") return false;
    source.workspace.acceptBaseline(read.value);hydrateFrom(read.value, ticket);
    const now = edit.value.snapshot().slices as Record<string, { baseline: unknown; incoming: unknown } | undefined>;
    const plain = (value: unknown): value is Record<string, unknown> => typeof value === "object" && value !== null && !Array.isArray(value);
    let changed = 0, applied = 0;
    const missing = new Set<string>();
    for (const [slice, value] of sent) {
      const shown = now[slice]?.incoming ?? now[slice]?.baseline, was = (before.slices as Record<string, { baseline: unknown } | undefined>)[slice]?.baseline;
      // A slice made of fields is judged field by field, like a partial Config save: one request can carry
      // several fields, and a Config save is two requests, so part of it can land.
      const parts: [string | undefined, unknown, unknown][] = plain(value) && plain(was)
        ? Object.keys(value).filter(key => !deepEqual(value[key], was[key])).map(key => [slice === baseConfig ? configFieldLabels[key as keyof AgentConfig] : sliceLabel(agentScenes, slice), value[key], plain(shown) ? shown[key] : undefined])
        : [[slice === baseText ? "Instructions" : sliceLabel(agentScenes, slice), value, shown]];
      for (const [name, was, is] of parts) { changed++;if (reflects(was, is)) applied++;else if (name) missing.add(name); }
    }
    return { applied: applied === 0 ? "none" as const : applied === changed ? "all" as const : "part" as const, missing: [...missing] };
  }
  // Once nothing is unsaved the unsendable change has been undone, so a later attempt starts afresh.
  watch(() => sessionState.value.dirty, dirty => { if (!dirty) stuckSlices.value = null; });
  source.bridge.unreconciled = () => unreconciledSections().length > 0;
  source.bridge.reconcile = reconcile;
  source.bridge.anyDirty = keys => keys.some(slice => (sessionState.value.slices as Record<string, { dirty: boolean } | undefined>)[slice]?.dirty === true);
  source.bridge.stuck = () => {
    const dirty = Object.entries(sessionState.value.slices as Record<string, { dirty: boolean } | undefined>).filter(([, state]) => state?.dirty).map(([slice]) => slice);
    return stuckSlices.value !== null && dirty.length > 0 && dirty.every(slice => stuckSlices.value!.includes(slice));
  };
  source.bridge.save = async section => {
    mirrorDrafts();
    stuckSlices.value = null;
    // A domain whose last save was not confirmed is read back first, so an accepted write is never sent twice blind.
    // So is the agent after a change could not be sent because settings it needs had not loaded: this is the retry.
    const last = edit.value.snapshot().lastOutcome, notSent = last !== null && last.status !== "confirmed" && last.error instanceof WriteNotSentError;
    if ((edit.value.snapshot().unreconciledDomains.length || notSent) && !await reconcile()) return { status: "unconfirmed", error: new Error("The agent could not be read back.") };
    const outcome = await saveEdits(section === "all" ? undefined : sectionDomains[section]);
    // Still not sendable straight after reloading the settings: reloading again will not help, and the message says so.
    if (notSent && outcome.status !== "confirmed" && outcome.error instanceof WriteNotSentError) { outcome.error.afterReload = true;stuckSlices.value = outcome.error.slices; }
    return outcome;
  };
  source.bridge.discard = section => {
    const current = loose();
    current.discard(section ? Object.keys(current.snapshot().slices).filter(slice => (sectionDomains[section] as readonly string[]).includes(domainOf(slice))) : undefined);
  };
  // Like P09's Reload instructions: the draft takes the text, then the read makes it the baseline, so the slice is clean.
  source.bridge.rebaseText = text => {
    const session = loose(), state = (session.snapshot().slices as Record<string, { status: string } | undefined>)[baseText];
    if (state?.status !== "ready" || session.snapshot().busy) return;
    if (session.snapshot().editing) session.change(baseText, text);
    session.hydrate(baseText, text, session.beginRead());
  };
  // A field label passes through; a slice key is named only if its scene gave it a label.
  source.bridge.label = key => sliceLabel(agentScenes, key) ?? (key.includes(".") ? undefined : key);
  const context: AgentSceneContext = {
    repository, activeContext, workspace: source.workspace, creation, edit, layout, saveEdits, hydrationProblems,
    beginConfigEditing() {
      const workspace = source.workspace;
      const route = workspace.route.value;
      if (route.kind !== "detail" || route.section !== "config" || !workspace.canEdit.value || workspace.busy.value || sessionState.value.busy) return false;
      workspace.beginConfigEditing();
      edit.value.startEditing();
      return true;
    },
    submitCreation: () => submitCreation(creation.value, scenes, { scope: activeContext.value.path, repository: repository.value }),
    scenes, claimed: claim => claimed(agentScenes, claim), noteImmediateSave: label => source.workspace.noteImmediateSave(label),
    scope: computed(() => activeContext.value.path?.segments.at(-1)?.display_name || "Tenant"),
    companion: { current, open(companion) { current.value = companion; }, close },
    state<T>(name: string, create: () => T) {
      return computed(() => { void epoch.value;if (!states.has(name)) states.set(name, create());return states.get(name) as T; });
    },
  };
  provide(key, context);
  return context;
}
/**
 * The element that scrolls `node`: its nearest ancestor with overflowing, scrollable content.
 * The page's scroller can be inside a component's shadow tree, so the walk follows slots and hosts.
 * For a scene that has to bring something of the page back into view (the Cancel message, for one).
 */
export function scrollerOf(node: HTMLElement): HTMLElement | null {
  const up = (element: HTMLElement): HTMLElement | null => element.assignedSlot ?? element.parentElement ?? ((element.getRootNode() as ShadowRoot).host as HTMLElement | undefined) ?? null;
  let scroller = up(node);
  while (scroller && !(scroller.scrollHeight > scroller.clientHeight && /auto|scroll/.test(getComputedStyle(scroller).overflowY))) scroller = up(scroller);
  return scroller;
}
export function useAgentScene(): AgentSceneContext {
  const context = inject(key);
  if (!context) throw new Error("Agent scene components must be mounted inside AgentsWorkspace.");
  return context;
}
/** A reactive view of a framework-free session: `const state = useSessionSnapshot(scene.edit)`. */
export function useSessionSnapshot<S>(session: ShallowRef<{ snapshot(): S; subscribe(listener: (snapshot: S) => void): () => void }>): ShallowRef<S> {
  const snapshot = shallowRef(session.value.snapshot()) as ShallowRef<S>;
  let stop = () => {};
  watch(session, current => { stop();snapshot.value = current.snapshot();stop = current.subscribe(next => { snapshot.value = next; }); }, { immediate: true });
  onScopeDispose(() => stop());
  return snapshot;
}

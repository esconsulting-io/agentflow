import { startupLoadingKey, startupReadsKey } from "./startup-readiness";
import { workspaceHost } from "../elements/host";
import { computed, inject, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from "vue";
import { AGENT_PAGE_SIZE, agentPath, agentSections, agentsContextKey, agentsPath, parseAgentsRoute, validateAgentConfig, visibleAgents } from "../lib/agents";
import { retainScope } from "../lib/workspace-scope";
import { isAdminSurfacePath } from "../lib/admin-surface-routes";
import { isReadOnlySystemAgent } from "../lib/agents/access";
import { WriteNotSentError } from "../lib/agents/write-outcome";
import type { WriteOutcome } from "../lib/agents/write-outcome";
import { leaveDecision } from "../lib/agents/scenes/p08";
import { SaveRefusedError } from "../lib/agents/scenes/registry";
import { ConfigFieldError, configNameTarget } from "../lib/agents/config";
import { cancelMessage, plainDiscard } from "../lib/agents/immediate-saves";
import { accessDenied, aggregateSaveOrder, conflictFound, domainSlices, dueDomains, instructionsConflict, saveEndsEdit, savedLabels } from "../lib/agents/aggregate-save";
import type { SaveAttempt } from "../lib/agents/aggregate-save";
import type { AgentCatalog, AgentConfig, AgentDetail, AgentResources, AgentSummary, AgentsRepository } from "../lib/agents";

type LoadState = "idle" | "loading" | "ready" | "error";
/** What is about to happen: a navigation to `path`, leaving the workspace (scope change, sign-out, unload), or finishing Edit on the open agent (Cancel). */
export type LeaveTarget = { kind: "navigate"; path: string } | { kind: "leave" } | { kind: "done" };
/**
 * Unsaved or running work that lives outside this composable (the creation session, for
 * example). A scene registers one so that navigation, scope changes, sign-out, history, unload
 * and Cancel ask before dropping it, through the same leave dialog.
 */
export interface LeaveGuard {
  /** Named in the leave dialog, for example "the new agent". */
  label: string;
  /** True when `target` would drop this work. */
  blocks(target: LeaveTarget): boolean;
  /** True while a write is running; leaving is refused outright. */
  isBusy?(): boolean;
  discard(): void;
  /** Resolve true when everything was saved. Without it, the leave dialog disables "Save changes" and offers Discard or Keep editing. */
  save?(): Promise<boolean>;
  /**
   * "uncertain" while the outcome of this work is unknown (for example a create whose answer never
   * came). If nothing else blocks, the leave dialog then offers Leave (keeping the work for checking,
   * `discard` is not called) and Keep editing, with no Save and no discard wording.
   */
  mode?(): "uncertain" | undefined;
  /**
   * For a guard in "uncertain" mode whose work is not "may already have been created" (P07: an agent
   * that exists with unfinished scope setup): the dialog's title and sentence, in place of the
   * generated ones. Used only when it is the single blocking guard. Leave still keeps the work and
   * `discard` is not called. (`advice` below is for the other form, a guard that blocks with Discard.)
   */
  leave?: { title: string; advice: string };
  advice?: string;
}
/**
 * How the workspace reads and saves through the edit session. Filled in by scene-context.ts, which
 * registers the existing Config form and instruction text as the default owners of their save
 * domains, so the header Save, the leave dialog's Save and every scene's contribution are one path.
 */
export interface SessionBridge {
  /** Unsaved session work, in one section's domains or in any. A domain whose last save is still unconfirmed counts: what is saved there is not known. */
  dirty(section?: "config" | "instructions"): boolean;
  /** True while a domain's last save was sent but not confirmed and no read has settled it. */
  unreconciled(): boolean;
  /** Read the agent back so that every unconfirmed save is settled. Resolves false when that read fails, otherwise whether the read shows all, part or none of what that save sent, and the names of the parts it does not show. */
  reconcile(): Promise<false | { applied: "all" | "part" | "none"; missing: string[] }>;
  /** True when any of these slices still has an unsaved change. */
  anyDirty(slices: readonly string[]): boolean;
  /** True when the only unsaved changes are ones that still could not be sent after their settings were reloaded: saving again cannot help. */
  stuck(): boolean;
  /** Save the dirty domains for a section, or all, in the aggregate order. */
  save(section: "config" | "instructions" | "all"): Promise<WriteOutcome<string[]>>;
  discard(section?: "config" | "instructions"): void;
  /** Called before a detail read starts, so its result can be recognised as stale later. */
  readStarted(agentId: string): void;
  /** Called with the detail a read returned. */
  readFinished(detail: AgentDetail): void;
  /** What to call something a save message names as not saved: a field label passes through, a slice key becomes its scene's label, anything unknown is undefined. */
  label(key: string): string | undefined;
  /**
   * The saved instruction text changed (someone else saved it) under a text draft the user has not
   * touched: the session's text slice takes it as both its baseline and its draft, so it is not an
   * unsaved change. Never called for a draft the user typed.
   */
  rebaseText(text: string): void;
}
export const noSessionBridge = (): SessionBridge => ({ dirty: () => false, save: async () => ({ status: "confirmed", value: [] }), discard: () => {}, readStarted: () => {}, readFinished: () => {}, rebaseText: () => {}, label: key => key, unreconciled: () => false, reconcile: async () => ({ applied: "none" as const, missing: [] }), stuck: () => false, anyDirty: () => false });
const domainLabels: Record<string, string> = { config: "Config", instructions: "Instructions", builder: "Prompt Builder" };
const named = (domains: readonly string[]) => domains.map(domain => domainLabels[domain] ?? domain).join(" and ");
/** Why a later step of a Save was refused for access, after an earlier step was saved. */
const accessReasons: Record<string, string> = { config: "you don’t have permission to change this agent", instructions: "you don’t have permission to change these instructions", builder: "you don’t have permission to change this agent’s prompt blocks" };
/**
 * What to tell the user after a save that was not fully confirmed. Each message says what
 * happened to the changes and names the action that exists. One term throughout: unsaved changes
 * are "still available", as this app has always said. Save can be pressed again: after an
 * unconfirmed save it first checks what was saved, and after a change that could not be sent it
 * first reloads the agent's settings.
 */
export function saveOutcomeMessage(outcome: Exclude<WriteOutcome<string[]>, { status: "confirmed" }>, label: (key: string) => string | undefined = key => key, attempt: SaveAttempt = {}): string {
  const labelled = (keys: readonly string[]) => { const names = keys.map(label);return names.every((name): name is string => Boolean(name)) ? names.join(", ") : null; };
  /** A change that could not be sent at all, with the reason and what Save will do about it. */
  const unsent = (keys: readonly string[], afterReload: boolean) => {
    const what = labelled(keys) ?? "some changes", need = keys.length > 1 || !labelled(keys) ? "they need" : "it needs";
    // After a reload that did not help, the way out is to drop that change, not to save again.
    return afterReload
      ? `Still couldn’t save ${what}: settings ${need} didn’t load. Undo or discard ${keys.length > 1 || !labelled(keys) ? "those changes" : "that change"} to continue.`
      : `Couldn’t save ${what} because settings ${need} didn’t load. Save again to reload them.`;
  };
  const reloaded = outcome.error instanceof WriteNotSentError && outcome.error.afterReload;
  if (outcome.status === "rejected") {
    if (outcome.error instanceof WriteNotSentError) return `${unsent(outcome.error.slices, reloaded)} Your unsaved changes are still available.`;
    // A value the form itself can name as the reason (P02: an unavailable model, an unsupported effort): say it.
    // The same words whether P02's pre-save check found it or `saveConfig` did right before its request.
    const refusedField = outcome.error instanceof SaveRefusedError && outcome.error.cause instanceof ConfigFieldError ? outcome.error.cause : null;
    // Any other scene's pre-save check refused the whole Save and said why: the reason is shown where Save was pressed.
    if (outcome.error instanceof SaveRefusedError && !refusedField) return `${outcome.error.reason} Nothing was saved. Your unsaved changes are still available.`;
    const guidance = ((refusedField ?? outcome.error) as { guidance?: unknown } | null)?.guidance;
    if (typeof guidance === "string" && guidance) return `Couldn’t save changes. ${guidance} Your unsaved changes are still available.`;
    // Access was lost after Edit began (P15, permission-changed): the agent having been editable proves nothing about this write.
    if (accessDenied(outcome.error)) return "Couldn’t save changes. You don’t have permission to change this agent, so nothing was saved. Your unsaved changes are still available.";
    // Refused, or never sent: the text this app has always shown for a failed save.
    return "Couldn’t save changes. Your unsaved changes are still available.";
  }
  // The server answered and a read shows the changes are not there.
  const notApplied = outcome.observed !== undefined;
  const yet = (remaining: readonly string[]) => remaining.length ? ` ${named(remaining)} ${remaining.length > 1 ? "weren’t" : "wasn’t"} saved yet.` : "";
  if (outcome.status === "unconfirmed") {
    // The first step of several is the one in doubt (P15, confirmation-error): it is named, apart from the sections that were never sent.
    const [first, ...later] = attempt.due ?? [];
    if (first && later.length) return notApplied
      ? `${named([first])} changes weren’t saved and are still available.${yet(later)}`
      : `Couldn’t confirm ${named([first])}; those changes are still available. Save again to check what was saved.${yet(later)}`;
    return notApplied
      ? "Your changes weren’t saved. They’re still available; save again to retry."
      : "Couldn’t confirm the save. Your changes are still available; save again to check what was saved.";
  }
  const failed = named([outcome.failed]);
  const rest = yet(outcome.remaining);
  // The failed domain itself saved some of its changes: say that part was saved, and which part was not.
  if (outcome.within) {
    const lead = outcome.completed.length ? `Saved ${named(outcome.completed)} and part of ${failed}.` : `Saved part of ${failed}.`;
    if (outcome.within.reason === "unsent") return `${lead} ${unsent(outcome.within.unsaved, reloaded)} Those changes are still available.${rest}`;
    const names = labelled(outcome.within.unsaved);
    return `${lead} ${names ? `Not saved: ${names}. Those changes are still available.` : `Some ${failed} changes weren’t saved and are still available.`}${rest}`;
  }
  const saved = `Saved ${named(outcome.completed)}.`;
  if (outcome.cause === "rejected") {
    if (accessDenied(outcome.error)) return `${saved} Couldn’t save ${failed}: ${accessReasons[outcome.failed] ?? "you don’t have permission to change it"}. Those changes are still available.${rest}`;
    // The conflict has one owner: Block Preview states it beside Reload instructions, so on that section the alert only says what was and was not saved.
    if (instructionsConflict(outcome.error)) return attempt.section === "instructions" ? `${saved} Couldn’t save ${failed}.${rest}` : `${saved} Couldn’t save ${failed}: the saved instructions changed after you started editing.${rest}`;
    return `${saved} Couldn’t save ${failed}; those changes are still available. Save again to retry.${rest}`;
  }
  return notApplied
    ? `${saved} ${failed} changes weren’t saved and are still available.${rest}`
    : `${saved} Couldn’t confirm ${failed}; those changes are still available. Save again to check what was saved.${rest}`;
}
const sameConfig = (a: AgentConfig, b: AgentConfig) => (Object.keys(a) as (keyof AgentConfig)[]).every(key => a[key] === b[key]) && Object.keys(a).length === Object.keys(b).length;
const sectionOf: Record<string, "config" | "instructions"> = { config: "config", instructions: "instructions", builder: "instructions" };
export type WorkspaceControl = "nameField" | "leaveClose" | "editToggle";
export interface WorkspaceBrowserLeaveGuard{required:boolean;request:(proceed:()=>void)=>void}
/** `browserLeaveGuard` is an optional owner guard (main's Tools, Knowledge Bases and other pages), consulted after restoring browser history; default Agent behavior is unchanged. */
export function useAgentsWorkspace(source: () => AgentsRepository, options: { session?: SessionBridge; browserLeaveGuard?: () => WorkspaceBrowserLeaveGuard | null; navigationHeading?: () => HTMLElement | null } = {}) {
  const browserLeaveGuard = options.browserLeaveGuard;
  const repository = computed(source);
  const runtime = inject(workspaceHost, null)?.runtime;
  const location = ref(window.location.pathname + window.location.search + window.location.hash);
  const route = computed(() => {
    const url = new URL(location.value, window.location.origin);
    const path = runtime?.allowed(url.pathname) === false ? "/unavailable" : url.pathname;
    return parseAgentsRoute(path, url.search);
  });
  const initialRoute = route.value;
  const listFilters = shallowRef({ query: initialRoute.query, sort: initialRoute.sort, direction: initialRoute.direction });
  const catalog = shallowRef<AgentCatalog | null>(null), detail = shallowRef<AgentDetail | null>(null), resources = shallowRef<AgentResources | null>(null);
  const catalogState = ref<LoadState>("idle"), detailState = ref<LoadState>("idle"), resourceState = ref<LoadState>("idle");
  const selected = computed(() => catalog.value?.agents.find(agent => agent.id === route.value.agentId) ?? null);
  const rows = computed(() => visibleAgents(catalog.value?.agents ?? [], listFilters.value));
  const pageCount = computed(() => Math.ceil(rows.value.length / AGENT_PAGE_SIZE));
  const page = ref(1);
  const pageRows = computed(() => rows.value.slice((page.value - 1) * AGENT_PAGE_SIZE, page.value * AGENT_PAGE_SIZE));
  const editing = ref(false), draftConfig = ref<AgentConfig | null>(null), draftInstructions = ref("");
  const busy = ref(false), saveError = ref<string | null>(null), configError = ref<string | null>(null), announcement = ref("");
  const leaveOpen = ref(false), menuOpen = ref(false), pageHeading = ref<HTMLElement | null>(null);
  const controls = new Map<WorkspaceControl, () => HTMLElement | null>();
  /** Hand over a control (see `WorkspaceControl`). Returns the function that takes it back. */
  function registerControl(name: WorkspaceControl, get: () => HTMLElement | null) { controls.set(name, get);return () => { if (controls.get(name) === get) controls.delete(name); }; }
  const control = (name: WorkspaceControl) => { const element = controls.get(name)?.() ?? null;return element?.isConnected ? element : null; };
  const focusControl = (name: WorkspaceControl) => control(name)?.focus({ preventScroll: true });
  /** Sections the current save message is about. It is shown there, not on unrelated sections. */
  const saveErrorSections = ref<readonly string[]>([]);
  // A partial save is a warning (something was saved); every other failed save is critical.
  const saveErrorTone = ref<"critical" | "warning">("critical");
  // The control a refused save names, when the form that refused it can say (P02's Config fields): the alert offers to go there.
  const saveErrorTarget = ref<{ label: string; selector: string; section: "config" | "instructions" | null } | null>(null);
  /**
   * Counts Save presses. The save alert is keyed by it, so a Save refused again with the same words is a
   * new alert and is announced again, instead of leaving an unchanged one that says nothing (Fix A).
   */
  const saveAttempt = ref(0);
  /** The current save alert is the blank-Name refusal said on another section; it goes once the name is valid (Fix A). */
  const nameRefusal = ref(false);
  // Shown after a confirmed save, until the next edit, save or agent.
  const savedNotice = ref<string | null>(null);
  /** The section a section Save's confirmation is about; the confirmation goes when that section is edited again. */
  const savedSection = ref<"config" | "instructions" | null>(null);
  /** True when the last save left the saved state changed or unknown, so its message must outlive "Keep editing". */
  let outcomeMatters = false;
  /** Slices the current save message names as unsendable, so the message can go once they are undone. */
  const saveErrorSlices = ref<readonly string[] | null>(null);
  watch(() => saveErrorSlices.value !== null && !session.anyDirty(saveErrorSlices.value), undone => { if (undone && !busy.value) { saveError.value = null;outcomeMatters = false;saveErrorSlices.value = null; } });
  /** What the read before leaving found out about an earlier unconfirmed save; shown in the leave dialog. */
  const leaveNotice = ref<string | null>(null);
  /**
   * The visible result of Cancel (P08): what its read-back found about an earlier unconfirmed save,
   * or that the changes were discarded. `tone` follows the outcome: "warning" when part or none of
   * that save was applied.
   */
  /** What Cancel left on the page. `saved` lists the immediate-save labels the message names (`noteImmediateSave`), when it names any. */
  const cancelNotice = ref<{ message: string; tone: "info" | "warning"; saved?: readonly string[] } | null>(null);
  /** What the last read-back found: all, part or none of the earlier unconfirmed save applied. */
  let lastApplied: "all" | "part" | "none" | null = null;
  /** Which control started the running save, so only that one shows it is busy. */
  const savingFrom = ref<"header" | "section" | "dialog" | null>(null);
  /** What the open leave dialog is about: leaving, or finishing Edit (a guard blocked Cancel). */
  const leaveTarget = ref<LeaveTarget["kind"]>("leave");
  /**
   * What Save has already written during the current Edit while Edit stayed open (a section Save, or
   * the steps of a Save changes that finished before a later one failed), as save domains in the
   * order they were saved. Cancel cannot undo them, so when it discards other drafts it says they
   * were already saved (P15). Emptied when Edit ends.
   */
  const savedInEdit = new Set<string>();
  /** The failed Save whose message depends on the section in view, so the message can follow the section. */
  let failedSave: { outcome: Exclude<WriteOutcome<string[]>, { status: "confirmed" }>; due: readonly string[]; target: typeof saveErrorTarget.value } | null = null;
  /** A Config validation refusal was said on another section and has not been shown on its field yet. */
  let configRefused = false;
  /** Save domains the last unfinished Save never sent: the ones after the step it could not finish. */
  let unsentDomains: string[] = [];
  /** The section of the step the last unfinished Save could not finish. */
  let doubtedSection: "config" | "instructions" | null = null;
  /** True when the current save message is the plain "couldn't confirm" one, which the leave dialog states itself. */
  const saveErrorUnconfirmed = ref(false);
  /**
   * Which single statement the leave dialog leads with: the read before leaving failed; a save is
   * still unconfirmed; or the usual unsaved-changes question. One statement per path, never two
   * recommendations side by side.
   */
  const leaveState = computed(() => session.unreconciled() ? "unconfirmed" as const : "default" as const);
  /** A save message to show under that statement: only one the statement does not already make. */
  /** What the leave dialog offers, from its blocking guards and whether saving can help. */
  const leaveChoice = computed(() => leaveDecision({ guards: blockingGuards.value, stuck: saveStuck.value, target: leaveTarget.value, drafts: dirty.value }));
  /**
   * The dialog shows a save message only when it is the answer to the dialog's own Save. A message the page
   * already shows (from a Save pressed there) is the page's: repeated in the dialog it said the same thing
   * twice, once in the dialog's own sentence and once as an alert (review F7).
   */
  const saveErrorFromDialog = ref(false);
  const leaveAlert = computed(() => !saveErrorFromDialog.value || leaveState.value === "unconfirmed" && saveErrorUnconfirmed.value ? null : saveError.value);
  /** Saving again cannot help: the only unsaved changes are ones that could not be sent even after a reload. */
  const saveStuck = computed(() => session.stuck());
  const saveErrorHere = computed(() => saveError.value !== null && saveErrorSections.value.includes(route.value.section));
  const configDirty = computed(() => detail.value !== null && draftConfig.value !== null && JSON.stringify(draftConfig.value) !== JSON.stringify(detail.value.config));
  const instructionsDirty = computed(() => detail.value !== null && draftInstructions.value !== detail.value.instructions);
  const session = options.session ?? noSessionBridge();
  const dirty = computed(() => editing.value && (configDirty.value || instructionsDirty.value || session.dirty()));
  // A save message is about unsaved changes. Once there are none (the user undid them), it would contradict "No unsaved changes".
  watch(dirty, unsaved => { if (!unsaved && !busy.value && saveError.value !== null) { saveError.value = null;outcomeMatters = false; } if (unsaved) savedNotice.value = null; });
  /**
   * The saved instructions changed under an unsaved text draft, and a Save has found it. Until Reload
   * instructions settles it, Save changes cannot succeed, so it is not offered (row
   * config.agents.instructions.save-confirmation: "available when dirty and not busy/conflicted"; Fix A).
   * The repository holds the conflict; it is read again whenever it can have changed: after a Save, when a
   * read is adopted (Reload instructions ends with one), and when Edit starts or is reset.
   */
  const instructionsConflicted = ref(false);
  function syncConflict() {
    const repo = repository.value, id = detail.value?.id;
    instructionsConflicted.value = repo.mode === "live" && id !== undefined && repo.instructionsSnapshot(id)?.conflict === true;
  }
  /** True while Save changes is unavailable for that conflict: the text draft it concerns is still unsaved. */
  const saveBlocked = computed(() => instructionsConflicted.value && editing.value && (instructionsDirty.value || session.anyDirty(domainSlices.instructions)));
  watch(() => savedSection.value === "config" ? configDirty.value || session.dirty("config") : savedSection.value === "instructions" ? instructionsDirty.value || session.dirty("instructions") : false, again => { if (again && !busy.value) { savedNotice.value = null;savedSection.value = null; } });
  /**
   * Why Save changes is unavailable, for as long as it is (review F1). It does not depend on the last save
   * message: a section Save or anything else that takes that message down leaves the reason standing. The
   * page shows it on every section but Instructions, where Block Preview states the conflict beside Reload
   * instructions; the header's Save changes is described by it everywhere.
   */
  const saveBlockedReason = computed(() => saveBlocked.value ? "Save changes is unavailable: the saved instructions changed after you started editing. Reload instructions before saving." : null);
  /** True while the save alert on the page is itself the statement of that conflict, so the standing reason is not said twice. */
  const saveErrorIsConflict = ref(false);
  // The alert that states the conflict goes exactly when Save changes is offered again (review N2): the text was put
  // back, or the conflict was settled. P09 sets that alert aside on Instructions and puts it back elsewhere, so it is
  // taken down whenever it shows without a block, not only at the moment the block ends.
  watch(() => saveErrorIsConflict.value && saveError.value !== null && !saveBlocked.value && !busy.value, stale => {
    if (stale) { saveError.value = null;saveErrorTarget.value = null;failedSave = null;outcomeMatters = false; }
  });
  const canEdit = computed(() => selected.value?.editable === true && !isReadOnlySystemAgent(selected.value) && detailState.value === "ready");
  let catalogRequest: AbortController | null = null, detailRequest: AbortController | null = null, resourceRequest: AbortController | null = null;
  let alive = true, pendingLeave: (() => void) | null = null, pendingTarget: LeaveTarget = { kind: "leave" };
  const leaveGuards = shallowRef<readonly LeaveGuard[]>([]);
  function registerLeaveGuard(guard: LeaveGuard) { leaveGuards.value = [...leaveGuards.value, guard];return () => { leaveGuards.value = leaveGuards.value.filter(item => item !== guard); }; }
  const guardsBlocking = (target: LeaveTarget) => leaveGuards.value.filter(guard => guard.blocks(target));
  const guardBusy = () => leaveGuards.value.some(guard => guard.isBusy?.());
  /** Labels of registered guards holding unsaved work for the pending leave, for the dialog text. */
  const leaveGuardLabels = ref<string[]>([]);
  /** The blocking guards of the open leave dialog, for `leaveDecision`. */
  const blockingGuards = shallowRef<readonly LeaveGuard[]>([]);
  function askToLeave(action: () => void, target: LeaveTarget) { pendingLeave = action;pendingTarget = target;leaveTarget.value = target.kind;blockingGuards.value = guardsBlocking(target);leaveGuardLabels.value = blockingGuards.value.filter(guard => !guard.advice?.trim()).map(guard => guard.label);leaveOpen.value = true; }
  const navigationKey = "agentflowWorkspaceIndex";
  let historyIndex = 0;
  let pendingPop: (() => void) | null = null;
  let acceptedPopIndex: number | null = null;
  window.history.replaceState({ ...window.history.state, [navigationKey]: historyIndex }, "");

  const startupLoading = inject(startupLoadingKey, null);
  const startupReads = inject(startupReadsKey, null);
  let focusAfterStartup = false;
  let pendingHeadingLocation: string | null = null;

  async function focusHeading() {
    const requestedLocation = location.value;
    await nextTick();
    if (location.value !== requestedLocation) return;
    if (startupLoading?.value) {
      focusAfterStartup = true;
      return;
    }
    const target = (options.navigationHeading ?? (() => pageHeading.value))();
    if (target) {
      pendingHeadingLocation = null;
      target.focus({ preventScroll: true });
    } else if (startupReads?.size) {
      pendingHeadingLocation = requestedLocation;
    }
  }

  watch(() => startupLoading?.value, starting => {
    if (!starting && focusAfterStartup) {
      focusAfterStartup = false;
      void focusHeading();
    }
  }, { flush: "post" });

  watch(() => startupReads?.size ?? 0, count => {
    if (count > 0 || pendingHeadingLocation === null) return;
    const requested = pendingHeadingLocation;
    pendingHeadingLocation = null;
    if (location.value !== requested) return;
    const active = document.activeElement;
    if (active && active !== document.body && active !== document.documentElement) return;
    void focusHeading();
  }, { flush: "post" });
  function syncListFilters() {
    const next = parseAgentsRoute(window.location.pathname, window.location.search);
    const current = listFilters.value;
    if (current.query !== next.query || current.sort !== next.sort || current.direction !== next.direction) {
      listFilters.value = { query: next.query, sort: next.sort, direction: next.direction };
      page.value = 1;
    }
  }
  function updateLocation(focus = true, fromHistory = false) {
    const { pathname, search } = window.location;
    const nextContext = agentsContextKey(search);
    const restorePreviewContext = fromHistory && repository.value.mode === "demo" &&
      (isAdminSurfacePath(pathname) || pathname === agentsPath) && new URLSearchParams(search).has("provider") &&
      nextContext !== agentsContextKey(route.value.search);
    if (restorePreviewContext || (repository.value.mode === "live" && repository.value.contextKey !== nextContext)) {
      catalogRequest?.abort();detailRequest?.abort();resourceRequest?.abort();catalog.value = null;detail.value = null;resources.value = null;
      window.location.replace(window.location.href);return;
    }
    location.value = window.location.pathname + window.location.search + window.location.hash;
    syncListFilters();
    menuOpen.value = false;
    if (focus && !route.value.createRequested) void focusHeading();
  }
  function navigationPath(path: string) {
    const current = route.value;
    if (repository.value.mode === "live" || isAdminSurfacePath(current.pathname) ||
        isAdminSurfacePath(new URL(path, window.location.origin).pathname)) {
      return retainScope(path, current.search);
    }
    return path;
  }
  function commitNavigation(path: string, focus = true, replace = false) {
    path = navigationPath(path);
    if (runtime?.allowed(new URL(path, window.location.origin).pathname) === false) return;
    if (path !== location.value && runtime?.match(route.value.pathname) && runtime.beforeLeave?.() === false) return;
    if (path === location.value) { menuOpen.value = false;return; }
    if (repository.value.mode === "live" && repository.value.contextKey !== agentsContextKey(new URL(path, window.location.origin).search)) { window.location.assign(path);return; }
    if (replace) window.history.replaceState(window.history.state, "", path);
    else window.history.pushState({ [navigationKey]: ++historyIndex }, "", path);
    updateLocation(focus);
  }
  function leavesAgent(path: string) {
    const target = new URL(path, window.location.origin);
    return route.value.agentId !== parseAgentsRoute(target.pathname).agentId || repository.value.mode === "live" && repository.value.contextKey !== agentsContextKey(target.search);
  }
  function navigate(event: MouseEvent, path: string) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (busy.value || guardBusy()) return;
    path = navigationPath(path);
    if (dirty.value && leavesAgent(path) || guardsBlocking({ kind: "navigate", path }).length) { askToLeave(() => commitNavigation(path), { kind: "navigate", path });return; }
    commitNavigation(path);
  }
  function replaceQuery(value: string, key: "q" | "sort", direction?: string) {
    const params = new URLSearchParams(route.value.search);
    if (value) params.set(key, value);else params.delete(key);
    if (direction) params.set("dir", direction);
    page.value = 1;
    window.history.replaceState(window.history.state, "", agentsPath + (params.size ? `?${params}` : ""));updateLocation(false);
  }
  function sort(key: "name" | "description") { replaceQuery(key, "sort", route.value.sort === key && route.value.direction === "asc" ? "desc" : "asc"); }
  function setPage(requested: number) {
    if (!Number.isSafeInteger(requested)) return;
    page.value = Math.min(Math.max(requested, 1), Math.max(pageCount.value, 1));
  }
  const listPath = computed(() => agentsPath + route.value.search);
  const sectionPath = (section: Parameters<typeof agentPath>[1]) => agentPath(route.value.agentId!, section, route.value.search);

  async function loadCatalog() {
    catalogRequest?.abort();const request = catalogRequest = new AbortController();
    catalogState.value = "loading";catalog.value = null;announcement.value = route.value.kind === "list" ? "" : "Loading agents.";
    try {
      const result = await repository.value.list(request.signal);
      if (!alive || request !== catalogRequest) return;
      catalog.value = result;catalogState.value = "ready";announcement.value = route.value.kind === "list" ? "" : `${result.agents.length} agents loaded.`;
    } catch {
      if (!alive || request !== catalogRequest || request.signal.aborted) return;
      catalogState.value = "error";announcement.value = "";
    }
  }
  watch(pageCount, count => {
    if (page.value > Math.max(count, 1)) page.value = Math.max(count, 1);
  });
  async function loadResources() {
    resourceRequest?.abort();resources.value = null;
    if (!selected.value) { resourceState.value = "idle";return; }
    const loadingAnnouncement = "Loading agent resources.";
    const id = selected.value.id, request = resourceRequest = new AbortController();resourceState.value = "loading";announcement.value = loadingAnnouncement;
    try {
      const result = await repository.value.resources(id, request.signal);
      if (!alive || request !== resourceRequest || route.value.agentId !== id) return;
      resources.value = result;resourceState.value = "ready";
      if (announcement.value === loadingAnnouncement) announcement.value = "Agent resources loaded.";
    } catch {
      if (!alive || request !== resourceRequest || request.signal.aborted) return;
      resourceState.value = "error";
      if (announcement.value === loadingAnnouncement) announcement.value = "";
    }
  }
  async function loadDetail() {
    cancelNotice.value = null;setAside.value = null;
    detailRequest?.abort();detail.value = null;draftConfig.value = null;editing.value = false;saveError.value = null;configError.value = null;savedNotice.value = null;
    if (!selected.value) { detailState.value = "idle";return; }
    const id = selected.value.id, request = detailRequest = new AbortController();detailState.value = "loading";
    try {
      session.readStarted(id);
      const result = await repository.value.detail(id, request.signal);
      if (!alive || request !== detailRequest || route.value.agentId !== id) return;
      detail.value = result;draftConfig.value = { ...result.config };draftInstructions.value = result.instructions;detailState.value = "ready";
      // The detail is loaded. Scene hooks are isolated one by one; this guards the session's own bookkeeping, so that no fault there can turn a loaded agent into a load error.
      try { session.readFinished(result); } catch (error) { console.error("The edit session could not take the loaded agent detail.", error); }
    } catch {
      if (!alive || request !== detailRequest || request.signal.aborted) return;
      detailState.value = "error";
    }
  }
  /**
   * What scenes saved immediately during the current Edit (parent agents, resource assignments):
   * plural noun phrases from `scene.noteImmediateSave(label)`. Cancel cannot undo them, so its
   * message says they were already saved (`cancelMessage`). The set belongs to one Edit: it is
   * emptied when Edit ends, however it ends, and a report outside Edit is ignored.
   */
  const immediateSaves = new Set<string>();
  function noteImmediateSave(label: string) { if (editing.value && label.trim()) immediateSaves.add(label.trim()); }
  watch(editing, now => { if (!now) { immediateSaves.clear();savedInEdit.clear(); } });
  function startEditing(focus = true) {
    if (!canEdit.value || !detail.value) return;
    if (focus) inlineConfigSession.value = false;
    if (focus) { cancelNotice.value = null;savedNotice.value = null; }
    draftConfig.value = { ...detail.value.config };draftInstructions.value = detail.value.instructions;editing.value = true;syncConflict();
    if (focus) void nextTick(() => (route.value.section === "instructions" ? document.getElementById("agent-instructions") : control("nameField"))?.focus());
  }
  const inlineConfigSession = ref(false);
  const configResetVersion = ref(0);
  const otherDraftsDirty = computed(() => instructionsDirty.value || session.dirty("instructions"));
  watch(dirty, changed => {
    if (changed && inlineConfigSession.value && !busy.value) { cancelNotice.value = null;savedNotice.value = null; }
  });
  function beginConfigEditing() {
    if (route.value.section !== "config" || editing.value || busy.value || !canEdit.value) return;
    inlineConfigSession.value = true;startEditing(false);
  }
  watch(() => route.value.section, (section, prior) => {
    if (prior !== "config" || section === "config" || !inlineConfigSession.value) return;
    inlineConfigSession.value = false;
    if (!dirty.value && !busy.value) editing.value = false;
  });
  async function clearConfigDraft() {
    if (busy.value || guardBusy() || !canEdit.value || !detail.value || !draftConfig.value) return;
    const agentId = detail.value.id;
    if (session.unreconciled() && !await settle()) return;
    if (!alive || detail.value?.id !== agentId || route.value.section !== "config") return;
    session.discard("config");draftConfig.value = { ...detail.value.config };
    configError.value = null;nameRefusal.value = false;configRefused = false;configResetVersion.value++;
    if (saveErrorSections.value.includes("config")) { saveError.value = null;saveErrorTarget.value = null; }
  }
  /** `from` names the control that started it: the header Save changes, a section Save, or the leave dialog. */
  async function save(section: "config" | "instructions" | "all" = "all", from: "header" | "section" | "dialog" = section === "all" ? "dialog" : "section") {
    if (busy.value || !canEdit.value || !detail.value || !draftConfig.value) return false;
    const id = detail.value.id;
    // The message is shown where the user acted, too: a Save changes from Tools must not fail silently there.
    const acting = route.value.section;
    // The instruction text as the user left it: untouched means this Save has nothing of theirs to say about it.
    const textUntouched = !instructionsDirty.value && !session.anyDirty(domainSlices.instructions);
    // Every Save starts by taking down what the last one said, whether or not it gets as far as a request.
    saveAttempt.value++;nameRefusal.value = false;saveErrorIsConflict.value = false;saveErrorFromDialog.value = false;
    configRefused = false;unsentDomains = [];cancelNotice.value = null;savedNotice.value = null;saveErrorTone.value = "critical";saveErrorTarget.value = null;saveError.value = null;saveErrorSlices.value = null;leaveNotice.value = null;saveErrorUnconfirmed.value = false;failedSave = null;
    if (section !== "instructions" && configDirty.value) {
      configError.value = validateAgentConfig(draftConfig.value);
      if (configError.value) {
        // Config shows the reason on its field and takes focus there. Anywhere else the field is out of sight,
        // so the refusal is said where Save was pressed, names the field's section and leads to it.
        if (acting === "config") void nextTick(() => control("nameField")?.focus());
        else {
          saveError.value = `${configError.value.replace(/\.$/, "")} in Config. Nothing was saved. Your unsaved changes are still available.`;
          saveErrorTarget.value = { ...configNameTarget };
          saveErrorSections.value = [acting];outcomeMatters = false;configRefused = true;nameRefusal.value = true;
        }
        return false;
      }
    }
    busy.value = true;savingFrom.value = from;
    // The control that was pressed: it is disabled while the Save runs, which drops focus to the page.
    const pressed = document.activeElement instanceof HTMLElement && document.activeElement !== document.body ? document.activeElement : null;
    let endedEdit = false;
    // The domains this Save is about to send, in the aggregate order (builder, Instructions, Config).
    const due = dueDomains(section, { config: configDirty.value || session.dirty("config"), instructions: instructionsDirty.value, anyDirty: session.anyDirty });
    // A Save that first has to check an earlier unconfirmed one may stop at that read: nothing of this Save was sent, so its message names no step.
    const settling = session.unreconciled();
    try {
      // One path: the session runs every dirty domain's registered owner in the aggregate order.
      const outcome = await session.save(section);
      if (!alive || route.value.agentId !== id) return false;
      // A read this Save made can show instruction text another admin saved meanwhile. Under a draft the user never
      // touched that is not their unsaved change (review N2): it used to leave the page "unsaved" for good, with a Save
      // changes that wrote nothing. A draft the user did type is left alone; the conflict check is what guards that.
      if (textUntouched) rebaseText();
      // Steps that were written stay written whatever happens next, so Cancel can say so.
      for (const domain of outcome.status === "confirmed" ? due : outcome.status === "partial" ? outcome.completed : []) if ((aggregateSaveOrder as readonly string[]).includes(domain)) savedInEdit.add(domain);
      if (outcome.status !== "confirmed") {
        // Only the instructions conflict is worded by section (its own section states it beside Reload instructions).
        failedSave = outcome.status === "partial" && instructionsConflict(outcome.error) ? { outcome, due, target: null } : null;
        saveError.value = saveOutcomeMessage(outcome, session.label, { due: settling && outcome.status === "unconfirmed" ? undefined : due, section: acting });
        saveErrorSlices.value = outcome.error instanceof WriteNotSentError ? outcome.error.slices : null;
        saveErrorTone.value = outcome.status === "partial" ? "warning" : "critical";
        // A step refused after an earlier one was saved can name its control too (the instructions conflict's Reload).
        const target = outcome.status === "rejected" || outcome.status === "partial" && outcome.cause === "rejected" ? (outcome.error as { target?: { label?: unknown; selector?: unknown; section?: unknown } } | null)?.target : null;
        saveErrorTarget.value = target && typeof target.label === "string" && typeof target.selector === "string" ? { label: target.label, selector: target.selector, section: target.section === "config" || target.section === "instructions" ? target.section : null } : null;
        // "Go to Instructions" is for a Save pressed elsewhere: on that section the user is already beside Reload instructions.
        if (failedSave) { failedSave.target = saveErrorTarget.value;if (acting === failedSave.target?.section) saveErrorTarget.value = null; }
        saveErrorUnconfirmed.value = outcome.status === "unconfirmed" && outcome.observed === undefined;
        // A partial or unconfirmed save changed, or may have changed, what is saved: the statement stays until the next save or a discard.
        outcomeMatters = outcome.status !== "rejected";
        // For Cancel: what this Save never sent, after the step in doubt. Kept by domain, not by section: the
        // instruction text is its own draft even when the step in doubt is the Prompt Builder beside it (Fix A).
        const doubted = outcome.status === "partial" ? outcome.failed : due[0], unsent = outcome.status === "partial" ? outcome.remaining : outcome.status === "unconfirmed" ? due.slice(1) : [];
        unsentDomains = [...new Set(unsent.filter(domain => domain !== doubted))];
        doubtedSection = sectionOf[doubted ?? ""] ?? null;
        const domains = outcome.status === "partial" ? [...outcome.completed, outcome.failed, ...outcome.remaining] : [];
        saveErrorSections.value = section === "all" ? [...new Set([...(domains.length ? domains.map(domain => sectionOf[domain] ?? domain) : ["config", "instructions"]), acting])] : [section];
        // An instructions conflict makes Save changes unavailable on every section until it is settled, so every
        // section says why and leads to Reload instructions (Instructions itself states it beside that button).
        if (conflictFound(outcome.error)) { saveErrorSections.value = agentSections.map(item => item.id);saveErrorIsConflict.value = true; }
        saveErrorFromDialog.value = from === "dialog";
        return false;
      }
      // A section Save that leaves other sections unsaved says what it saved, not that the page's changes are saved
      // (review F1), and is announced as that too (N1). "Changes saved." is never said while anything is unsaved (N2).
      const partly = dirty.value, saved = partly ? section === "all" ? null : `${domainLabels[section]} saved.` : "Changes saved.";
      const liveSaveConfirmed = !partly && repository.value.mode === "live";
      announcement.value = liveSaveConfirmed ? "Changes saved and confirmed by AgentFlow." : (saved ?? "");
      savedNotice.value = saved;savedSection.value = section === "all" ? null : section;
      // Save changes ends Edit once the whole sequence has succeeded (P15, config.agents.edit.save-done).
      // A section Save stays in Edit (save-tab), and the leave dialog's Save goes on to its destination.
      // Work a leave guard holds for Edit (it blocks "done") is not this Save's to drop, so Edit stays open for it.
      if (saveEndsEdit({ from, unsaved: dirty.value, heldForEdit: guardsBlocking({ kind: "done" }).length > 0 })) { editing.value = false;configError.value = null;endedEdit = true; }
      return true;
    } catch { saveErrorFromDialog.value = from === "dialog";saveError.value = "Couldn’t save changes. Your unsaved changes are still available.";outcomeMatters = false;saveErrorSections.value = section === "all" ? [...new Set(["config", "instructions", acting])] : [section];return false; }
    finally {
      syncConflict();
      busy.value = false;savingFrom.value = null;
      if (!endedEdit) void nextTick(() => restoreFocus(pressed, from));
    }
  }
  function restoreFocus(pressed: HTMLElement | null, from: "header" | "section" | "dialog") {
    if (!alive || !pressed?.isConnected) return;
    const active = document.activeElement;
    if (active !== null && active !== document.body && active !== pressed) return;
    const usable = (element: Element) => !(element as HTMLButtonElement).disabled;
    const target = usable(pressed) ? pressed : from === "dialog" ? control("leaveClose") : null;
    if (target && target !== active && usable(target)) target.focus({ preventScroll: true });
    // A later render can still disable the pressed control (the leave dialog's Save, once the conflict it found is known): move on then.
    if (target !== pressed) return;
    const observer = new MutationObserver(() => {
      if (usable(pressed)) return;
      observer.disconnect();restoreFocus(pressed, from);
    });
    observer.observe(pressed, { attributes: true, attributeFilter: ["disabled"] });
    setTimeout(() => observer.disconnect(), 1000);
  }
  // The refusal named a blank Name. Once the name is valid its cause is gone, so the alert goes too, without waiting for the next Save.
  watch(() => nameRefusal.value && draftConfig.value !== null && validateAgentConfig(draftConfig.value) === null, fixed => {
    if (!fixed) return;
    nameRefusal.value = false;configRefused = false;configError.value = null;
    if (!busy.value) { saveError.value = null;saveErrorTarget.value = null; }
  });
  // A Config validation refusal said on another section: on arriving at Config (by "Go to Name" or the section link)
  // the field states the reason again, after the shell has cleared field errors for the new section.
  watch(() => route.value.section, section => {
    if (!configRefused || section !== "config") return;
    configRefused = false;
    void nextTick(() => { if (alive && editing.value && draftConfig.value && route.value.section === "config") configError.value = validateAgentConfig(draftConfig.value); });
  });
  // A save message that depends on the section in view is said again for the section the user moves to.
  watch(() => route.value.section, section => {
    if (!failedSave || saveError.value === null || busy.value) return;
    saveError.value = saveOutcomeMessage(failedSave.outcome, session.label, { due: failedSave.due, section });
    saveErrorTarget.value = section === failedSave.target?.section ? null : failedSave.target;
  });
  /**
   * One Config baseline (P08, adversarial review B1/B2). The form, the edit session's `config.base`
   * and the repository's Config diff must start from the same saved values. A read that already is
   * the repository's baseline (a detail read, a confirmed or observed Config save) is taken as it is.
   * A read made by another save (Instructions) can carry a newer Config written by someone else:
   * it is adopted into all three only while Config has no unsaved changes, and otherwise left out,
   * so the form, the session and the next Config save keep diffing against what the user started
   * from and never send back fields they did not touch.
   */
  /** The text draft follows the saved text it was never changed from. */
  function rebaseText() {
    if (!detail.value || draftInstructions.value === detail.value.instructions) return;
    draftInstructions.value = detail.value.instructions;session.rebaseText(detail.value.instructions);
  }
  function adoptRead(result: AgentDetail) {
    const repo = repository.value, live = repo.mode === "live";
    // Whether the text draft is still what was saved, judged before this read replaces what was saved.
    const untouched = detail.value !== null && draftInstructions.value === detail.value.instructions && !session.anyDirty(domainSlices.instructions);
    try { adopt(result, repo, live); } finally { if (untouched && !busy.value) rebaseText(); }
  }
  function adopt(result: AgentDetail, repo: AgentsRepository, live: boolean) {
    const base = live ? repo.formBaseline(result.id) : null;
    const known = !live || base === null || sameConfig(base, result.config);
    // Set aside, not dropped (re-check N1): it is adopted as soon as Config is clean again.
    if (!known && detail.value && (configDirty.value || session.dirty("config"))) { detail.value = { ...result, config: detail.value.config };setAside.value = result;return; }
    setAside.value = null;
    detail.value = result;syncConflict();
    if (!known) {
      draftConfig.value = { ...result.config };repo.adoptFormBaseline(result.id, result.config);
      try { session.readStarted(result.id);session.readFinished(result); } catch (error) { console.error("The edit session could not take the newer saved Config.", error); }
    }
    // The name and description a read shows as saved are what the list shows too.
    if (catalog.value) catalog.value = { ...catalog.value, agents: catalog.value.agents.map(a => a.id === result.id ? { ...a, ...result.identity, name: detail.value!.config.name, description: detail.value!.config.description } : a) };
  }
  /** A newer saved Config that arrived while Config had unsaved changes; adopted once it has none. */
  const setAside = shallowRef<AgentDetail | null>(null);
  function adoptSetAside() {
    const held = setAside.value;
    if (!held || !alive || route.value.agentId !== held.id || !detail.value || busy.value || configDirty.value || session.dirty("config")) return;
    // Only its Config: the instruction text the page shows may be newer than that read.
    adoptRead({ ...held, instructions: detail.value.instructions, instructionsEditable: detail.value.instructionsEditable });
  }
  // Config became clean (Cancel or Discard reset it, or the user undid the change): take the newer saved Config.
  watch(() => setAside.value !== null && !busy.value && !configDirty.value && !session.dirty("config"), clean => { if (clean) adoptSetAside(); });
  /** A confirmed save of the Config form or the instruction text becomes the saved detail the page shows. */
  function acceptSaved(result: AgentDetail, part: "config" | "instructions") {
    if (!alive || route.value.agentId !== result.id) return;
    if (part === "instructions") { draftInstructions.value = result.instructions;adoptRead(result);return; }
    setAside.value = null;
    detail.value = result;
    draftConfig.value = { ...result.config };
    if (catalog.value) catalog.value = { ...catalog.value, agents: catalog.value.agents.map(a => a.id === result.id ? { ...a, ...result.identity, name: result.config.name, description: result.config.description } : a) };
  }
  /** A reconciling read: the saved detail is replaced and the drafts are kept. */
  function acceptBaseline(result: AgentDetail) {
    if (!alive || route.value.agentId !== result.id) return;
    adoptRead(result);
  }
  function resetEditing() {
    session.discard();
    if (detail.value) { draftConfig.value = { ...detail.value.config };draftInstructions.value = detail.value.instructions; }
    editing.value = false;configError.value = null;saveError.value = null;savedNotice.value = null;failedSave = null;instructionsConflicted.value = false;
    // The drafts are back at their baselines, so a newer saved Config set aside meanwhile is shown now.
    adoptSetAside();
  }
  /**
   * Before leaving Edit or discarding, a save that was sent but never confirmed is read back, so the
   * page does not go on showing a value the server may have replaced. On success the leave dialog
   * can say what that read found. Resolves false when the read fails.
   */
  async function settle() {
    if (!session.unreconciled()) return true;
    busy.value = true;
    try {
      const found = await session.reconcile();
      if (!alive || !found) return false;
      saveError.value = null;outcomeMatters = false;
      lastApplied = found.applied;
      leaveNotice.value = announcement.value = found.applied === "all" ? "Your earlier save was applied." : found.applied === "none" ? "Your earlier save wasn’t applied."
        : `Part of your earlier save was applied.${found.missing.length ? ` Not applied: ${found.missing.join(", ")}.` : ""}`;
      return true;
    } finally { busy.value = false; }
  }
  /**
   * Cancel from the header (P08): leave Edit and drop the agent's drafts at once, with no
   * whole-agent confirmation. Writes already committed on their own (assignments) stay saved.
   * A save that was never confirmed is read back first, as Discard does, so the page shows what is
   * saved; Cancel still leaves if that read fails, and the agent is read again. Work held outside the
   * agent's drafts (a registered leave guard) is not the editor's to drop, so it still asks.
   */
  async function cancelEditing() {
    if (busy.value || guardBusy() || !editing.value) return;
    if (guardsBlocking({ kind: "done" }).length) { askToLeave(resetEditing, { kind: "done" });return; }
    const hadChanges = dirty.value, reconciling = session.unreconciled();lastApplied = null;
    // Taken now, while Edit is still on. With nothing saved immediately, every message below is exactly what it was.
    // What Save itself already wrote is named only when this Cancel drops other drafts: that is when "discarded" could read as undoing it.
    const labels = [...(hadChanges ? savedLabels([...savedInEdit]) : []), ...immediateSaves];
    // Domains the last Save never sent, after the step it could not confirm, and still unsaved now.
    const stillUnsaved = (domain: string) => domain === "config" ? configDirty.value || session.dirty("config") : domain === "instructions" ? instructionsDirty.value || session.anyDirty(domainSlices.instructions) : session.anyDirty(domainSlices[domain] ?? []);
    const dropped = reconciling ? unsentDomains.filter(stillUnsaved) : [];
    // In another section they are "your other draft changes". Beside the step in doubt (the text under an
    // unconfirmed Prompt Builder save) "other" would not say which, so the draft is named.
    const droppedNote = !dropped.length ? null : dropped.every(domain => sectionOf[domain] !== doubtedSection) ? "Your other draft changes were discarded." : `Your unsaved ${named(dropped)} changes were discarded.`;
    const unchecked = reconciling && !await settle();
    if (!alive || !editing.value) return;
    // The read-back's finding stays on the page, so what Cancel returned to is no surprise.
    const read = reconciling && !unchecked ? leaveNotice.value : null, applied = lastApplied;
    // Drafts the read-back did not account for (another section's) are dropped by this Cancel too: say so beside its finding.
    const found = read && droppedNote ? `${read} ${droppedNote}` : read;
    resetEditing();leaveNotice.value = null;
    if (unchecked) {
      // Visible too (review B3): once the agent is read again the page says what happened, and a failed read shows its own error.
      announcement.value = "Couldn’t check what was saved. Reloading this agent to show what was saved.";
      await loadDetail();
      if (alive && detailState.value === "ready") cancelNotice.value = { message: cancelMessage("Changes discarded. Your earlier save couldn’t be checked, so this agent was reloaded to show what is saved.", labels)!, tone: "warning", ...(labels.length ? { saved: labels } : {}) };
      return;
    }
    const told = cancelMessage(found ?? (hadChanges ? plainDiscard : null), labels);
    cancelNotice.value = told === null ? null : { message: told, tone: found && applied !== "all" ? "warning" : "info", ...(labels.length ? { saved: labels } : {}) };
    announcement.value = told === null ? "Edit cancelled." : `${told} Edit cancelled.`;
  }
  function requestLeave(action: () => void) { if (busy.value || guardBusy()) return;if (dirty.value || guardsBlocking({ kind: "leave" }).length) askToLeave(action, { kind: "leave" });else action(); }
  function keepEditing() {
    if (busy.value) return;
    leaveOpen.value = false;pendingLeave = null;leaveNotice.value = null;
    // A Save refused in the dialog changed nothing, so its message goes with the dialog. One that saved part, or may
    // have, stays. So does one that names a control to fix (an unsupported effort: review N5): its cause still stands,
    // and from here on it is the page's alert. A message from a Save pressed on the page was never the dialog's.
    if (!outcomeMatters && saveErrorFromDialog.value && !saveErrorTarget.value) saveError.value = null;
    saveErrorFromDialog.value = false;
  }
  async function discardAndLeave() {
    if (busy.value || guardBusy()) return;
    // Discarding returns to what is saved, so that is read back first when a save was never confirmed.
    // Discard is the user's choice to drop their changes, though: a failed read never keeps them here.
    const unchecked = session.unreconciled() && !await settle();
    if (!alive) return;
    const leave = pendingLeave, staying = pendingTarget.kind === "done", blocking = blockingGuards.value.length ? guardsBlocking(pendingTarget) : [];
    resetEditing();for (const guard of blocking) guard.discard();leaveOpen.value = false;pendingLeave = null;leaveNotice.value = null;leave?.();
    if (unchecked) {
      // Still on the agent's page: read it again now, so it shows what is saved or says it cannot.
      announcement.value = staying ? "Couldn’t check what was saved. Reloading this agent to show what was saved." : "Couldn’t check what was saved. This agent shows what was saved the next time you open it.";
      if (staying) void loadDetail();
    }
  }

  /** Leave from the "leave" kind of dialog: uncertain work is kept for checking, so nothing is discarded. */
  function leaveKeepingWork() {
    if (busy.value || guardBusy() || leaveChoice.value.kind !== "leave") return;
    const leave = pendingLeave;leaveOpen.value = false;pendingLeave = null;leaveNotice.value = null;leave?.();
  }
  async function saveAndLeave() {
    const blocking = blockingGuards.value.length ? guardsBlocking(pendingTarget) : [];
    // That Save may itself have found work that cannot be saved (P09: it discovered an instructions conflict):
    // the dialog is decided again for the same pending leave, so it stops offering Save and says why.
    if (dirty.value && !await save()) { blockingGuards.value = guardsBlocking(pendingTarget);leaveGuardLabels.value = blockingGuards.value.filter(guard => !guard.advice?.trim()).map(guard => guard.label);return; }
    // A guard that cannot save from here, or whose save did not finish, keeps the dialog open and says why.
    for (const guard of blocking) {
      if (!guard.save) { failedSave = null;saveErrorFromDialog.value = true;saveError.value = `${guard.label[0].toUpperCase()}${guard.label.slice(1)} can’t be saved from here. Keep editing to finish it, or discard it.`;outcomeMatters = false;saveErrorSections.value = [route.value.section];return; }
      if (!await guard.save()) { saveErrorFromDialog.value = true;saveError.value ??= "Couldn’t save changes. Your unsaved changes are still available.";return; }
    }
    editing.value = false;leaveOpen.value = false;const leave = pendingLeave;pendingLeave = null;leave?.();
  }
  async function setAvailability(agent: AgentSummary, available: boolean) {
    const result = await repository.value.setAvailability(agent.id, available);
    if (catalog.value) catalog.value = { ...catalog.value, agents: catalog.value.agents.map(a => a.id === result.id ? result : a) };
    announcement.value = `Availability updated for ${result.name}.`;
  }
  /** Stops waiting for the page to be free, when a deferred Back is no longer wanted. */
  let stopWaiting: (() => void) | null = null;
  /** Run `action` now, or as soon as no save, read-back or guarded operation is running. The page says it is finishing first. */
  function whenFree(action: () => void) {
    stopWaiting?.();stopWaiting = null;
    if (!busy.value && !guardBusy()) { action();return; }
    const from = location.value;
    announcement.value = "Finishing the current operation before going back.";
    const stop = watch(() => busy.value || guardBusy(), running => {
      if (running) return;
      stop();stopWaiting = null;
      // Only if the user is still where they pressed Back, with no question already open.
      if (alive && location.value === from && !leaveOpen.value) action();
    });
    stopWaiting = stop;
  }
  function popstate(event: PopStateEvent) {
    const target = window.location.pathname + window.location.search + window.location.hash;
    const targetIndex = typeof event.state?.[navigationKey] === "number" ? event.state[navigationKey] as number : historyIndex - 1;
    const delta = targetIndex - historyIndex;
    if (pendingPop) {
      if (delta) {
        window.history.go(-delta);
        return;
      }
      const prompt = pendingPop;
      pendingPop = null;
      prompt();
      return;
    }
    const owner = acceptedPopIndex === targetIndex ? null : browserLeaveGuard?.();
    acceptedPopIndex = null;
    if (owner?.required) {
      const requestLeave = () => owner.request(() => {
        if (delta) {
          acceptedPopIndex = targetIndex;
          window.history.go(delta);
        } else {
          window.history.replaceState(window.history.state, "", target);
          updateLocation(true, true);
        }
      });
      if (delta) {
        pendingPop = requestLeave;
        window.history.go(-delta);
      } else {
        window.history.replaceState({ ...window.history.state, [navigationKey]: historyIndex }, "", location.value);
        requestLeave();
      }
      return;
    }
    if (busy.value || guardBusy() || dirty.value && leavesAgent(target) || guardsBlocking({ kind: "navigate", path: target }).length) {
      const prompt = () => whenFree(() => {
        if (dirty.value && leavesAgent(target) || guardsBlocking({ kind: "navigate", path: target }).length) askToLeave(() => { window.history.go(delta); }, { kind: "navigate", path: target });
        else if (delta) window.history.go(delta);
      });
      if (delta) {
        pendingPop = prompt;
        window.history.go(-delta);
      } else {
        window.history.replaceState({ [navigationKey]: historyIndex }, "", location.value);
        prompt();
      }
      return;
    }
    historyIndex = targetIndex;
    updateLocation(true, true);
  }
  function beforeUnload(event: BeforeUnloadEvent) { if (dirty.value || busy.value || guardBusy() || guardsBlocking({ kind: "leave" }).length || browserLeaveGuard?.()?.required) event.preventDefault(); }
  watch(repository, () => {
    catalogRequest?.abort();detailRequest?.abort();resourceRequest?.abort();
    catalogRequest = null;detailRequest = null;resourceRequest = null;
    catalog.value = null;detail.value = null;resources.value = null;
    detailState.value = "idle";resourceState.value = "idle";
    draftConfig.value = null;draftInstructions.value = "";editing.value = false;
    pendingLeave = null;leaveOpen.value = false;saveError.value = null;configError.value = null;
    location.value = window.location.pathname + window.location.search + window.location.hash;syncListFilters();menuOpen.value = false;
    void loadCatalog();
  });
  watch([() => route.value.agentId, catalogState], () => { void loadDetail();void loadResources(); }, { immediate: true });
  onMounted(() => { window.addEventListener("popstate", popstate);window.addEventListener("beforeunload", beforeUnload);void loadCatalog(); });
  onBeforeUnmount(() => { alive = false;stopWaiting?.();catalogRequest?.abort();detailRequest?.abort();resourceRequest?.abort();window.removeEventListener("popstate", popstate);window.removeEventListener("beforeunload", beforeUnload); });
  return { route, catalog, selected, rows, pageRows, page, pageCount, detail, resources, catalogState, detailState, resourceState, editing, draftConfig, draftInstructions, busy, saveError, configError, configDirty, instructionsDirty, dirty, canEdit, announcement, leaveOpen, menuOpen, pageHeading,
    navigationPath, navigate, navigateTo: commitNavigation, requestLeave, replaceQuery, sort, setPage, listPath, sectionPath, loadCatalog, loadDetail, loadResources, startEditing, beginConfigEditing, clearConfigDraft, configResetVersion, inlineConfigSession, otherDraftsDirty, save, cancelEditing, keepEditing, saveErrorHere, saveErrorTone, saveErrorTarget, savedNotice, saveStuck, leaveNotice, cancelNotice, savingFrom, leaveTarget, leaveChoice, leaveKeepingWork, leaveState, leaveAlert, discardAndLeave, saveAndLeave, setAvailability, registerLeaveGuard, leaveGuardLabels, control, acceptSaved, acceptBaseline, noteImmediateSave, saveAttempt, registerControl, focusControl, saveBlocked, saveBlockedReason, saveErrorIsConflict };
}

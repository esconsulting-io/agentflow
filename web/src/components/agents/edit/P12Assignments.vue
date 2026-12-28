<script setup lang="ts">
// P12 · The assigned resources of one section of a saved agent, and their immediate assignment.
// Owner: the P12 scene session. Acorn ResourceAssignment holds the picker, both searches and the
// assigned table. Choosing or removing an item writes at once: there is no staged selection, and
// nothing here belongs to the edit session's Save or Cancel.
import { computed, nextTick, onBeforeUnmount, reactive, ref, shallowRef, watch } from "vue";
import LoadingStatus from "../../LoadingStatus.vue";
import { AcornBadge, AcornCollection, AcornDataTable, AcornButton, AcornConfirmationDialog, AcornBox, AcornFilterSet, AcornInlineAlert, AcornMenu, AcornMenuItem, AcornResourceAssignment, AcornStack, AcornSwitch } from "@es-agentflow/acorn-ui-vue";
import type { AcornDataTableInstance, CollectionActionRequestDetail, CollectionValue, DataTableColumn, DataTableSort, DataTableValue, FilterSetChangeDetail } from "@es-agentflow/acorn-ui-vue";
import type { AcornResourceAssignmentRef, ConfirmationDialogActionDetail, MenuSelectDetail, ResourceAssignmentChangeRequestDetail, ResourceAssignmentInspectRequestDetail, ResourceAssignmentResource, ResourceAssignmentValue } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import TableRecordIdentity from "../../tables/TableRecordIdentity.vue";
import type { AgentResource, AgentResources, ResourceSection } from "../../../lib/agents";
import { recordTablerIcon } from "../../../lib/record-icons";
import { PartialToolChangeError, assignedIds, failedSections, resourceNouns } from "../../../lib/agents/resources";
import type { AssignedResource, ReadResources, ResourceStatus } from "../../../lib/agents/resources";
import { WriteRejectedError, WriteUnconfirmedError, classifyWriteError } from "../../../lib/agents/write-outcome";
import { unsettledDeleteStep } from "../../../lib/agents/delete";
import { assignmentHostSlots, closeAssignmentPicker, focusAssignmentTitle, keepAssignedRowsInView } from "./P12AssignmentInternals";
import { useP17DeleteState } from "./P17Delete";
import type { AssignmentHostSlots } from "./P12AssignmentInternals";
import { useAgentScene } from "../scene-context";
import { openAssignedResourceDetails, openedResourceDetails, resourceDetailsDrawerId } from "./P13Open";
import { createAssignmentStore, resetAssignmentStore } from "../../../lib/agents/scenes/p12";
import type { AssignmentRetry } from "../../../lib/agents/scenes/p12";
import { acceptFilters, availabilityFilter, emptyFilters, filterChoices, matchesAvailability } from "../../../lib/collection-filters";

const props = defineProps<{
  section: ResourceSection;
  /** The section's name as the navigation shows it: the title of the assignment. */
  label: string;
  agentName: string;
  items: AgentResource[];
  loading: boolean;
  error: boolean;
  /** True in Edit, for someone who may change this agent. */
  editable: boolean;
}>();
const emit = defineEmits<{ retry: [] }>();

const scene = useAgentScene();
const store = scene.state("p12.assignments", () => reactive(createAssignmentStore()));
const agentId = computed(() => scene.workspace.route.value.agentId);
// The store belongs to one agent. A new agent starts clean, and a result for the earlier one is ignored.
watch(agentId, id => { if (store.value.agentId !== id) resetAssignmentStore(store.value, id); }, { immediate: true });

const noun = computed(() => resourceNouns[props.section]);
// The section's title is its name in the navigation (registry row config.agents.detail.section.artifacts: "Artifacts").
// What is assigned there are artifact types, which is what the sentences about them say (`noun`).
const title = computed(() => props.label);
const live = computed(() => scene.repository.value.mode === "live");
const statusOf = (item: AgentResource): ResourceStatus => (item as Partial<AssignedResource>).status ?? (item.available ? "available" : "unavailable");
const reasons = computed<Record<Exclude<ResourceStatus, "available">, string>>(() => ({
  // Only assigned rows carry a reason, and removing one of these cannot be undone here: the row says so before Remove is pressed.
  unavailable: `Not available at ${scene.scope.value} · can’t be added back`,
  disabled: "Turned off in the tool catalog · can’t be added back",
  missing: "No longer in the catalog · can’t be added back",
}));
// Assigned items always show. An unassigned item is offered only when it can be assigned here.
const listed = computed(() => {
  const rows = props.items.filter(item => item.assigned || statusOf(item) === "available") as AssignedResource[];
  // Categories stay together, in catalog order within one; uncategorised items come last.
  const groups = [...new Set(rows.map(item => item.group ?? ""))].sort((a, b) => Number(!a) - Number(!b) || a.localeCompare(b));
  return groups.flatMap(group => rows.filter(item => (item.group ?? "") === group));
});
const assigned = computed(() => listed.value.filter(item => item.assigned));
const addable = computed(() => listed.value.filter(item => !item.assigned));
const pending = computed(() => store.value.pending !== null);
const blocked = computed(() => pending.value || store.value.unreconciled || store.value.reconciling);
const query = computed(() => store.value.queries[props.section] ?? "");
const filterFields = [availabilityFilter];
const filters = computed(() => store.value.filters[props.section] ?? emptyFilters);
const availability = computed(() => filterChoices(filters.value, 'availability'));
const filteredAssigned = computed(() => assigned.value.filter(item => matchesAvailability(statusOf(item) === 'available', availability.value)));
const hasFilters = computed(() => Boolean(query.value.trim() || availability.value.length));
function changeFilters(event: CustomEvent<FilterSetChangeDetail>) {
  const next = acceptFilters(event);
  if (next) store.value.filters[props.section] = next;
}
function changeCollectionFilters(event: CustomEvent<FilterSetChangeDetail>) {
  if (event.detail.validation.valid) store.value.filters[props.section] = event.detail.value;
}
function clearFilters() {
  delete store.value.filters[props.section];
  store.value.queries[props.section] = "";
}
// A notice belongs to its section. While what is saved is unknown it shows on every section, because every section is blocked until the reload.
const notice = computed(() => { const current = store.value.notice;return current && (current.section === props.section || store.value.unreconciled) ? current : null; });
const noticeMany = computed(() => resourceNouns[store.value.notice?.section ?? props.section].many);
// One catalog that could not be read fails only its own section.
const catalogFailed = computed(() => failedSections(scene.workspace.resources.value).includes(props.section));
// While what is saved is unknown the controls stay in place, disabled; the notice is the one place that says why.
const locked = computed(() => store.value.unreconciled || store.value.reconciling);
const approvalColumn = computed(() => props.section === "tools" && live.value && scene.workspace.selected.value?.kind === "main");
const propertyColumns = computed(() => [
  { id: "availability", label: "Availability" },
  ...(approvalColumn.value ? [{ id: "approval", label: "Approval" }] : []),
]);
const resourceIcons = { skills: "page.skills", artifacts: "page.artifacts", tools: "page.tools", "knowledge-bases": "page.knowledge-bases", guardrails: "page.guardrails" } as const;

const value = computed<ResourceAssignmentValue>(() => {
  // The row slots read these; a new value makes the component repaint its rows.
  void scene.companion.current.value;void store.value.approvalBusy.length;void JSON.stringify(store.value.approvalShown);
  const categorised = listed.value.some(item => item.group);
  const resources: ResourceAssignmentResource[] = listed.value.map(item => {
    const status = statusOf(item);
    // In a categorised list the uncategorised items get their own heading, or they would read as part of the last category.
    const group = item.group ?? (categorised ? "Other" : undefined);
    // A row that cannot be assigned here says that one fact, not the catalog's description as well.
    return { id: item.id, label: item.name, icon: recordTablerIcon(item, resourceIcons[props.section]), expanded: expanded(item.id), ...(expanded(item.id) ? { controls: resourceDetailsDrawerId } : {}), ...(item.description && status === "available" ? { description: item.description } : {}), ...(group ? { group } : {}), ...(status === "available" ? {} : { unavailableReason: reasons.value[status] }) };
  });
  return {
    // A row opens its details when it is pressed anywhere outside its own controls (the component's inspect request):
    // The native identity button opens details; the trailing menu owns membership removal.
    title: title.value, resources, selectedIds: assigned.value.map(item => item.id), surface: "drawer", selectedPresentation: "details", readOnly: !props.editable, inspectable: true,
    ...(props.section === "tools" ? { drawerCheckboxAlign: "start" } : {}),
    ...(assigned.value.length ? { selectedSearch: { query: query.value, label: `Search assigned ${noun.value.many}` } } : {}),
    ...(availability.value.length ? { selectedFilterIds: filteredAssigned.value.map(item => item.id) } : {}),
    ...(pending.value || store.value.reconciling ? { status: "loading" as const, statusMessage: pending.value ? "Saving…" : `Reloading ${noticeMany.value}…` }
      // Unknown saved state: disabled, with the notice above as the explanation. The picker only points to it.
      : store.value.unreconciled ? { status: "error" as const, statusMessage: "Unavailable until the reload above." }
      // An empty catalog says so, instead of the picker's "No matching options."
      : { status: "ready" as const, ...(listed.value.length ? {} : { statusMessage: `No ${noun.value.many} available to add.` }) }),
  };
});

const names = (ids: readonly string[]) => ids.map(id => props.items.find(item => item.id === id)?.name ?? noun.value.one);
/** A change in words: "add Find a time", or once done "Added Find a time". Names are never rewritten. */
function describe(added: readonly string[], removed: readonly string[], done = false) {
  const part = (ids: readonly string[], verb: string) => ids.length === 1 ? `${verb} ${names(ids)[0]}` : `${verb} ${ids.length} ${noun.value.many}`;
  const parts = [added.length ? part(added, done ? "added" : "add") : "", removed.length ? part(removed, done ? "removed" : "remove") : ""].filter(Boolean);
  const text = parts.join(" and ") || `${done ? "changed" : "change"} the ${noun.value.many}`;
  return done ? text[0].toUpperCase() + text.slice(1) : text;
}
/** True while the result of an operation started for `id` may still be shown. */
function current(id: string, epoch: number, repository: unknown) { return store.value.epoch === epoch && agentId.value === id && scene.repository.value === repository; }
function show(result: AgentResources) { scene.workspace.resources.value = result; }

/** Why a refused change was refused, as far as the answer says. */
function cause(error: unknown) {
  const status = typeof error === "object" && error !== null ? (error as { status_code?: unknown }).status_code : undefined;
  if (status === 401 || status === 403) return " You don’t have permission to change this agent.";
  if (status === 404 || status === 409) return " The agent or the item has changed since this page loaded.";
  if (typeof status === "number") return " The server didn’t accept the change.";
  return error instanceof WriteRejectedError ? ` ${error.message}` : "";
}
// A failure is shown where the user is: the notice's action takes focus, which also brings it into view.
const noticeAction = ref<HTMLButtonElement | null>(null), assignment = ref<AcornResourceAssignmentRef | null>(null);
// Close the modal picker before moving focus to the notice, so its focus trap cannot hide recovery.
// A notice with no action (a change held for an unsettled delete) still must not sit under an open picker: focus goes to the assignment's title.
function focusNotice() { closeAssignmentPicker(assignment.value?.element);void nextTick(() => void nextTick(() => { if (noticeAction.value) noticeAction.value.focus();else focusAssignmentTitle(assignment.value?.element); })); }
/** A control that was disabled while it had focus drops focus to the page. Put it back on the assignment's title. */
// It waits a frame first: the details Panel closing for a removed row gives focus to the page heading, and that comes first.
function keepFocus() { requestAnimationFrame(() => requestAnimationFrame(() => { if (document.activeElement === document.body) focusAssignmentTitle(assignment.value?.element); })); }
// Host content inside the component: Bulk actions beside Add, and the notices between its header and its list.
const hostSlots = shallowRef<AssignmentHostSlots | null>(null);
watch(assignment, current => { keepAssignedRowsInView(current?.element);hostSlots.value = assignmentHostSlots(current?.element); }, { flush: "post" });
// What was said about the last save belongs to the section and the Edit session it happened in.
function forget() { const state = store.value;state.saved = null;if (state.notice?.kind === "saved") state.notice = null; }
onBeforeUnmount(forget);
// Leaving Edit also drops a refusal or part-saved notice: its only action is Try again, which read mode cannot offer.
// An unconfirmed one stays, with its Reload, because nothing else settles it.
watch(() => props.editable, editable => { if (editable) return;forget();if (store.value.notice && store.value.notice.kind !== "unconfirmed") store.value.notice = null; });
const immediateLabels: Record<ResourceSection, string> = { skills: "Skill assignments", artifacts: "Artifact type assignments", tools: "Tool assignments", "knowledge-bases": "Knowledge base assignments", guardrails: "Guardrail assignments" };
/** Tells the host an immediate save happened in this Edit session, so Cancel does not claim it was discarded (host seam from P14). */
function noteImmediateSave(label: string) { scene.noteImmediateSave(label); }

/**
 * Sends a change as what to add and what to remove. The repository applies it to the list it reads at that
 * moment, so assignments someone else saved since this page loaded are kept. Preview data has one user and
 * only a whole-list save.
 */
function write(add: readonly string[], remove: readonly string[]) {
  const repository = scene.repository.value, id = agentId.value!;
  if (live.value) return repository.changeResources(id, props.section, { add, remove });
  return repository.saveResources(id, props.section, [...assignedIds(props.items).filter(item => !remove.includes(item)), ...add]);
}
/** Makes `target` the assigned IDs shown here, as a change from what is shown now. */
function assign(target: readonly string[]) {
  const now = assignedIds(props.items);
  return change({ add: target.filter(item => !now.includes(item)), remove: now.filter(item => !target.includes(item)) });
}
/** Saves one change now. One assignment write at a time per agent. What the list already shows is not sent again. */
async function change(delta: { add: readonly string[]; remove: readonly string[] }) {
  const id = agentId.value, state = store.value;
  if (!id || !props.editable || blocked.value) return;
  const now = assignedIds(props.items), add = delta.add.filter(item => !now.includes(item)), remove = delta.remove.filter(item => now.includes(item));
  // Nothing left to do: the change is already what is saved, so a notice offering to retry it goes.
  if (!add.length && !remove.length) { if (state.notice?.section === props.section && state.notice.retry?.kind === "assign") state.notice = null;return; }
  const section = props.section, epoch = state.epoch, repository = scene.repository.value, what = describe(add, remove), done = describe(add, remove, true), retry: AssignmentRetry = { kind: "assign", add: [...add], remove: [...remove] };
  // The agent's delete is unsettled, so it may not exist: nothing is sent or read for it, and there is nothing to try again until the delete is checked.
  if (held(id)) { state.saved = null;state.notice = { section, kind: "rejected", text: `Couldn’t ${what}. ${unsettledDeleteStep}`, held: true };focusNotice();return; }
  const detailsOpen = remove.some(item => expanded(item));
  const started = ++state.changes;
  state.pending = section;state.notice = null;state.saved = null;
  try {
    const result = await write(add, remove);
    if (!current(id, epoch, repository)) { if (agentId.value === id && scene.repository.value === repository) void scene.workspace.loadResources();return; }
    show(result);
    // The saved list already had this state (changed elsewhere): the fresh list is shown and nothing is claimed as saved.
    if (!(result as ReadResources).unchanged) { state.saved = { section, text: `Saved. ${done}.` };noteImmediateSave(immediateLabels[section]); }
    // When the removed row's details were open, the details Panel closes and gives focus to the page heading (the companion's fallback).
    if (!detailsOpen) keepFocus();
  } catch (error) {
    if (!current(id, epoch, repository)) return;
    const observed = error instanceof WriteUnconfirmedError ? error.observed as AgentResources | undefined : undefined;
    if (classifyWriteError(error) === "rejected") {
      state.notice = { section, kind: "rejected", text: `Couldn’t ${what}. Nothing was saved.${cause(error)}`, retry };
      // The section is read again after a refusal, so the list and the picker show what can be done now. If that read fails too, the list stays as it was.
      // A newer change may finish first; its result is the newer truth, so this read is then dropped.
      void repository.resources(id, new AbortController().signal, { only: [section] }).then(result => { if (current(id, epoch, repository) && state.changes === started) show(result); }, () => {});
    } else if (observed) {
      show(observed);
      // Part of it was saved, and Cancel must not claim otherwise.
      if (retry.add.some(item => assignedIds(observed[section]).includes(item)) || retry.remove.some(item => !assignedIds(observed[section]).includes(item))) noteImmediateSave(immediateLabels[section]);
      state.notice = { section, kind: "partial", text: `Couldn’t ${what} completely. The list shows what is saved now.`, retry };
    } else {
      state.unreconciled = true;
      // The main agent's tools are written one at a time. When a later write fails, the earlier ones stand and the list is
      // left as it was shown (registry row tool-main-partial): no read is made here, and none is claimed to have failed.
      state.notice = { section, kind: "unconfirmed", retry, text: error instanceof PartialToolChangeError ? `Couldn’t ${what} completely. Some of the change was saved and the list doesn’t show it yet. Reload the ${noun.value.many} to see what is saved.`
        : `The request to ${what} was sent, but whether it was saved isn’t known. Reload the ${noun.value.many} to see what is saved.` };
    }
    focusNotice();
  } finally { if (store.value === state && state.epoch === epoch) state.pending = null; }
}
/** True while a delete of this agent is unsettled (P17): every write to it is refused, with one reason. */
const held = (id: string) => live.value && scene.repository.value.deleteUnsettled(id);
// A held notice is about the unsettled delete. Once that is settled it has nothing left to say (checked on arriving too:
// the delete may have been settled while another section was on show).
const deletes = useP17DeleteState();
watch(() => Boolean(agentId.value && deletes.value.notices[agentId.value]?.kind === "unconfirmed"), unsettled => { if (!unsettled && store.value.notice?.held) store.value.notice = null; }, { immediate: true });
/** Reads what is saved after a write whose outcome is unknown, before anything is sent again. */
async function reconcile() {
  const id = agentId.value, state = store.value, pendingNotice = state.notice;
  if (!id || state.reconciling || !state.unreconciled) return;
  const epoch = state.epoch, repository = scene.repository.value;
  state.reconciling = true;
  try {
    const result = await repository.resources(id, new AbortController().signal);
    if (!current(id, epoch, repository)) return;
    show(result);state.unreconciled = false;
    const retry = pendingNotice?.retry, section = pendingNotice?.section ?? props.section, many = resourceNouns[section].many;
    const saved = !retry ? true : retry.kind === "assign" ? (ids => retry.add.every(item => ids.includes(item)) && !retry.remove.some(item => ids.includes(item)))(assignedIds(result[section]))
      : (result.tools.find(item => item.id === retry.toolId) as AssignedResource | undefined)?.approval === retry.enabled;
    state.notice = saved ? { section, kind: "saved", text: "The change was saved." }
      : { section, kind: "partial", text: retry?.kind === "approval" ? `The approval change for ${retry.name} wasn’t saved.` : `The change wasn’t fully saved. The list shows the ${many} saved now.`, ...(retry ? { retry } : {}) };
    // The earlier request did save something: it counts as an immediate save of this Edit, like one confirmed at once.
    const landed = !retry ? false : retry.kind === "approval" ? saved : retry.add.some(item => assignedIds(result[section]).includes(item)) || retry.remove.some(item => !assignedIds(result[section]).includes(item));
    if (landed) noteImmediateSave(retry?.kind === "approval" ? "Tool approval settings" : immediateLabels[section]);
    if (saved) keepFocus();else focusNotice();
  } catch {
    if (current(id, epoch, repository) && pendingNotice) state.notice = { ...pendingNotice, text: `The saved ${resourceNouns[pendingNotice.section].many} still couldn’t be read. Reload them again before making another change.` };
    focusNotice();
  } finally { if (store.value === state && state.epoch === epoch) state.reconciling = false; }
}
function retry() {
  const again = notice.value?.retry;
  if (!again) return;
  if (again.kind === "assign") void change(again);else void setApproval(again.toolId, again.name, again.enabled);
}

function requested(event: CustomEvent<ResourceAssignmentChangeRequestDetail>) { void assign([...event.detail.selectedIds]); }
// The catalog of this section could not be read: read again without disturbing the other sections.
const reloading = ref(false);
async function reloadCatalog() {
  const id = agentId.value, epoch = store.value.epoch, repository = scene.repository.value;
  if (props.error || !id) { emit("retry");return; }
  if (reloading.value) return;
  reloading.value = true;
  // Only this section's catalog is read again; the others keep what they show.
  try { const result = await repository.resources(id, new AbortController().signal, { only: [props.section] });if (current(id, epoch, repository)) show(result); }
  catch { /* The error stays; Retry is still there. */ }
  finally { reloading.value = false; }
}
function search(event: CustomEvent<{ query: string; clearFilters?: boolean }>) {
  if (event.detail.clearFilters) clearFilters();
  else store.value.queries[props.section] = event.detail.query;
}

// Bulk actions.
const menuTrigger = ref<HTMLButtonElement | null>(null);
/** Remove all waits for a yes. A single Remove never does. */
const confirming = ref(false);
function bulk(event: CustomEvent<MenuSelectDetail>) {
  if (event.detail.value === "add-all") void assign([...assigned.value, ...addable.value].map(item => item.id));
  else if (event.detail.value === "remove-all" && assigned.value.length) confirming.value = true;
}
// Acorn gap: a Menu opened with the pointer and dismissed without choosing leaves focus where it was before it
// opened (or nowhere), not on its trigger. Put it on the trigger unless the user moved it somewhere themselves.
let focusBeforeMenu: Element | null = null;
function menuChange(event: CustomEvent<{ open: boolean }>) {
  if (event.detail.open) { focusBeforeMenu = document.activeElement;return; }
  const before = focusBeforeMenu;
  requestAnimationFrame(() => {
    const active = document.activeElement;
    if (!confirming.value && (active === document.body || active === before)) menuTrigger.value?.focus({ preventScroll: true });
  });
}
const lost = computed(() => assigned.value.filter(item => statusOf(item) !== "available").length);
const removeAllMessage = computed(() => `${assigned.value.length === 1 ? `The 1 assigned ${noun.value.one}` : `All ${assigned.value.length} assigned ${noun.value.many}`} will be removed from ${props.agentName} right away. The ${noun.value.many} themselves are kept.${lost.value ? ` ${lost.value === 1 ? "1 of them is" : `${lost.value} of them are`} unavailable here and can’t be added again.` : ""}`);
function confirmed(event: CustomEvent<ConfirmationDialogActionDetail>) {
  confirming.value = false;
  if (event.detail.action === "confirm") void assign([]);
}
const statusLine = computed(() => pending.value ? "Saving…" : store.value.reconciling ? `Reloading ${noticeMany.value}…` : notice.value?.kind === "saved" ? notice.value.text : store.value.saved?.section === props.section ? store.value.saved.text : "");

const expanded = (id: string) => openedResourceDetails(scene)?.id === id && openedResourceDetails(scene)?.section === props.section;
function details(id: string, event: MouseEvent) {
  const item = props.items.find(candidate => candidate.id === id);
  if (item) openAssignedResourceDetails(scene, { section: props.section, id: item.id, name: item.name, returnFocus: event.currentTarget as HTMLButtonElement });
}
/** The row itself was pressed (pointer, or Enter or Space on the row): the same details, and focus comes back to the row. */
function inspect(event: CustomEvent<ResourceAssignmentInspectRequestDetail>) {
  const item = props.items.find(candidate => candidate.id === event.detail.id);
  const rowElement = [...assignment.value?.element?.querySelectorAll<HTMLElement>("[data-acorn-assignment-resource]") ?? []].find(node => node.dataset.acornAssignmentResource === event.detail.id);
  const opener = event.detail.opener;
  if (item && rowElement) openAssignedResourceDetails(scene, { section: props.section, id: item.id, name: item.name, returnFocus: opener && rowElement.contains(opener) ? opener : rowElement });
}

// Per-tool approval (main agent only): its own immediate write, with its own pending state.
const tool = (id: string) => props.items.find(item => item.id === id) as AssignedResource | undefined;
const approvalOf = (id: string) => store.value.approvalShown[id] ?? tool(id)?.approval ?? false;
const hasApproval = (id: string) => tool(id)?.approval !== undefined;
async function setApproval(toolId: string, name: string, enabled: boolean) {
  const id = agentId.value, state = store.value;
  if (!id || !props.editable || state.unreconciled || state.reconciling || state.approvalBusy.includes(toolId)) return;
  const epoch = state.epoch, repository = scene.repository.value, retry: AssignmentRetry = { kind: "approval", toolId, name, enabled };
  if (held(id)) { state.saved = null;state.notice = { section: "tools", kind: "rejected", text: `Couldn’t change approval for ${name}. ${unsettledDeleteStep}`, held: true };focusNotice();return; }
  // An approval change is a change like any other: a read started before it must not replace what it shows.
  state.changes++;
  state.approvalBusy.push(toolId);state.approvalShown[toolId] = enabled;state.notice = null;state.saved = null;
  try {
    await repository.setToolApproval(id, toolId, enabled);
    if (!current(id, epoch, repository)) return;
    const shown = scene.workspace.resources.value;
    if (shown) show({ ...shown, tools: shown.tools.map(item => item.id === toolId ? { ...item, approval: enabled } : item) });
    state.saved = { section: "tools", text: `Saved. ${name} ${enabled ? "now asks" : "no longer asks"} for approval.` };
    noteImmediateSave("Tool approval settings");
  } catch (error) {
    if (!current(id, epoch, repository)) return;
    if (classifyWriteError(error) === "rejected") state.notice = { section: "tools", kind: "rejected", text: `Couldn’t change approval for ${name}. Nothing was saved.${cause(error)}`, retry };
    else {
      state.unreconciled = true;
      state.notice = { section: "tools", kind: "unconfirmed", text: `The approval change for ${name} was sent, but whether it was saved isn’t known. Reload the tools to see what is saved.`, retry };
    }
    focusNotice();
  } finally {
    if (store.value === state && state.epoch === epoch) { state.approvalBusy = state.approvalBusy.filter(item => item !== toolId);delete state.approvalShown[toolId]; }
  }
}

// The host elements inside the component are shown only while they hold something.
const hasNotices = computed(() => Boolean(notice.value && notice.value.kind !== "saved"));
const hasBulk = computed(() => props.editable && listed.value.length > 0 && !hasFilters.value);
watch([hostSlots, hasNotices, hasBulk], ([slots, notices, bulkActions]) => { if (slots) { slots.notices.hidden = !notices;slots.actions.hidden = !bulkActions; } }, { immediate: true, flush: "post" });
// The same P12 owner keeps pending and unconfirmed writes visible in ResourceAssignment.
// Its read-only Tools view uses Collection and DataTable without changing assignment behavior.
const readTools = computed(() => props.section === "tools" && !props.editable && !props.loading && !props.error && !catalogFailed.value && !hasNotices.value && !blocked.value && !store.value.approvalBusy.length);
const ToolsDataTable = AcornDataTable as new () => AcornDataTableInstance<AssignedResource>;
const toolTableSort = ref<DataTableSort | null>(null);
const toolDescriptionPreview = (item: AgentResource) => item.description.trim().match(/^.*?[.!?](?=\s|$)/s)?.[0] ?? item.description.trim();
const toolAvailability = (item: AssignedResource) => statusOf(item) === "missing" ? "No longer in catalog" : statusOf(item) === "disabled" ? "Disabled in catalog" : item.available ? "Available" : "Unavailable for new assignments";
const readToolRows = computed(() => {
  const normalized = query.value.trim().toLocaleLowerCase();
  const rows = filteredAssigned.value.filter(item => `${item.name} ${item.description} ${item.toolType ?? ""} ${toolAvailability(item)}`.toLocaleLowerCase().includes(normalized));
  const current = toolTableSort.value;
  if (!current) return rows;
  const value = (item: AssignedResource) => current.columnId === "description" ? toolDescriptionPreview(item) : item.name;
  return rows.sort((a, b) => (current.direction === "desc" ? -1 : 1) * (value(a).localeCompare(value(b)) || a.id.localeCompare(b.id)));
});
const readToolsValue = computed<CollectionValue>(() => ({
  title: title.value, headingLevel: 3, search: { query: query.value, label: "Search assigned tools" }, filtered: Boolean(availability.value.length),
  ...(assigned.value.length ? { filterSet: { fields: filterFields, value: filters.value, label: "Filter assigned tools" } } : {}),
  result: !readToolRows.value.length ? { state: hasFilters.value ? "no-results" : "empty", heading: hasFilters.value ? "No matching tools" : "No tools assigned", description: availability.value.length ? "Try a different search or change the filters." : query.value.trim() ? "Try a different search." : "", ...(hasFilters.value ? { action: { id: "clear", label: availability.value.length ? "Clear filters" : "Clear search" } } : {}) }
    : { state: "ready" },
}));
const readToolColumns = computed<DataTableColumn<AssignedResource>[]>(() => [
  { id: "name", label: "Name", value: item => item.name, identity: true, sortable: true, minWidth: "10rem", responsivePriority: "primary" },
  { id: "description", label: "Description", value: toolDescriptionPreview, sortable: true, minWidth: "16rem", width: "44%", responsivePriority: "tertiary" },
  { id: "availability", label: "Availability", value: toolAvailability, minWidth: "9rem", width: "1%", responsivePriority: "secondary" },
  ...(approvalColumn.value ? [{ id: "approval", label: "Approval", value: (item: AssignedResource) => item.approval ? "Required" : "Not required", minWidth: "8rem", width: "1%", responsivePriority: "secondary" as const }] : []),
]);
const readToolTable = computed<DataTableValue<AssignedResource>>(() => ({
  label: "Selected Tools", rows: readToolRows.value, rowKey: item => item.id, columns: readToolColumns.value,
  sort: toolTableSort.value, responsive: "priority", priorityOverflow: "scroll", rowActivation: true, identitySize: "compact", captionVisibility: "visually-hidden", rowDividers: "header-only",
}));
function readToolsAction(event: CustomEvent<CollectionActionRequestDetail>) {
  if (event.detail.id === "clear") clearFilters();
}
function readToolSort(event: CustomEvent<DataTableSort | null>) { if (!props.loading && !props.error && !catalogFailed.value) toolTableSort.value = event.detail; }
</script>

<template>
  <AcornCollection :max-lines="0" v-if="readTools" :value="readToolsValue" @collection-action-request="readToolsAction" @collection-query-request="search" @collection-filter-change-request="changeCollectionFilters" @collection-clear-request="clearFilters">
    <ToolsDataTable :value="readToolTable" @data-table-sort-request="readToolSort">
      <template #header="{ column, sort: activeSort, requestSort }">
        <button v-if="column.sortable" type="button" data-acorn-table-header-action :disabled="loading || error || catalogFailed" @click="requestSort(activeSort?.columnId === column.id && activeSort.direction === 'asc' ? 'desc' : 'asc')">{{ column.label }}<AppIcon :name="activeSort?.columnId === column.id ? activeSort.direction === 'asc' ? 'action.sort-asc' : 'action.sort-desc' : 'action.sort'" /></button>
        <span v-else>{{ column.label }}</span>
      </template>
      <template #cell="{ row: item, columnId, value: cell }">
        <div v-if="columnId === 'name'" class="agent-assigned-tool-identity">
          <TableRecordIdentity class="agent-table-identity" :name="item.name" icon="page.tools" :record-icon="item" :action-label="`View ${item.name} details`" :aria-expanded="expanded(item.id)" :aria-controls="expanded(item.id) ? resourceDetailsDrawerId : undefined" @activate="details(item.id, $event)" />
          <AcornText v-if="item.toolType" class="agent-assigned-tool-type" tone="secondary"><span>{{ item.toolType }}</span></AcornText>
        </div>
        <AcornText v-else-if="columnId === 'description'" tone="secondary" class="agent-assigned-tool-description" :max-lines="2" expandable expansion="tooltip"><span data-acorn-table-description>{{ cell || '—' }}</span></AcornText>
        <AcornBadge v-else-if="columnId === 'availability'" :tone="item.available ? 'success' : 'warning'" size="sm">{{ cell }}</AcornBadge>
        <span v-else>{{ cell }}</span>
      </template>
    </ToolsDataTable>
  </AcornCollection>
  <!-- The assignment supplies the section's one heading; while it cannot render, the same title stands in for it. -->
  <AcornStack v-else-if="loading || error || catalogFailed">
    <AcornHeading size="xl"><h3>{{ title }}</h3></AcornHeading>
    <LoadingStatus v-if="loading" :aria-label="`Loading ${noun.many}`" :message="`Loading ${noun.many}…`" />
    <AcornInlineAlert v-else tone="critical" announcement="assertive">
      <div data-acorn-inline-alert-message><p>Couldn’t load {{ noun.many }}.</p></div>
      <div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm" :loading="reloading"><button type="button" :disabled="reloading" @click="reloadCatalog">Retry loading {{ noun.many }}</button></AcornButton></div>
    </AcornInlineAlert>
  </AcornStack>
  <AcornStack v-else>
    <!--
      Host content placed inside the component (see P12AssignmentInternals.ts): notices under its title and description,
      Bulk actions beside Add. If the component's markers are not found, both render here instead, directly above it.
    -->
    <Teleport :to="hostSlots ? hostSlots.notices : 'body'" :disabled="!hostSlots">
      <AcornStack v-if="hasNotices">
        <AcornInlineAlert v-if="notice && notice.kind !== 'saved'" :tone="notice.kind === 'rejected' ? 'critical' : 'warning'" announcement="assertive">
          <div data-acorn-inline-alert-message><p>{{ notice.text }}</p></div>
          <div v-if="notice.kind === 'unconfirmed' || (editable && notice.retry)" data-acorn-inline-alert-actions>
            <AcornButton variant="secondary" size="sm">
              <button v-if="notice.kind === 'unconfirmed'" ref="noticeAction" type="button" :disabled="store.reconciling" @click="reconcile">Reload {{ noticeMany }}</button>
              <!-- `blocked` cannot be true while this shows today (starting a change removes the notice; while unconfirmed it is Reload). It stays as a guard. -->
              <button v-else ref="noticeAction" type="button" :disabled="blocked" @click="retry">Try again</button>
            </AcornButton>
          </div>
        </AcornInlineAlert>
      </AcornStack>
    </Teleport>
    <Teleport :to="hostSlots ? hostSlots.actions : 'body'" :disabled="!hostSlots">
      <AcornMenu v-if="hasBulk" :label="`${title} bulk actions`" @menu-select="bulk" @menu-open-change="menuChange">
        <AcornButton variant="secondary" size="sm"><button ref="menuTrigger" type="button" data-acorn-menu-trigger :disabled="blocked">Bulk actions</button></AcornButton>
        <div data-acorn-menu-content>
          <AcornMenuItem value="add-all" :disabled="!addable.length"><AppIcon name="action.add" /><span>Add all</span></AcornMenuItem>
          <AcornMenuItem value="remove-all" :disabled="!assigned.length" destructive><AppIcon name="action.detach" /><span>Remove all</span></AcornMenuItem>
        </div>
      </AcornMenu>
    </Teleport>
    <AcornResourceAssignment data-responsive-table-policy="assignedResources"
      ref="assignment"
      :value="value"
      :property-columns="propertyColumns"
      @resource-assignment-change-request="requested"
      @resource-assignment-query-request="search"
      @resource-assignment-retry-request="reconcile"
      @resource-assignment-inspect-request="inspect"
    >
      <template v-if="assigned.length" #filters>
        <AcornFilterSet variant="compact" :fields="filterFields" :value="filters" :aria-label="`Filter assigned ${noun.many}`" @filter-set-change-request="changeFilters" />
      </template>
      <template #property="{ resource, column }">
        <AcornBadge v-if="column.id === 'availability'" :tone="resource.unavailableReason ? 'warning' : 'success'" size="sm">{{ resource.unavailableReason ? "Unavailable" : "Available" }}</AcornBadge>
        <template v-else-if="column.id === 'approval' && hasApproval(resource.id)">
          <!-- The label is a control of its own: pressing it switches approval and does not also open the row's details. -->
          <label v-if="editable" @click.stop><AcornStack direction="inline" align="start"><AcornSwitch size="sm"><input type="checkbox" role="switch" :aria-label="`Require approval: ${resource.label}`" :checked="approvalOf(resource.id)" :disabled="store.approvalBusy.includes(resource.id) || locked" :aria-busy="store.approvalBusy.includes(resource.id) ? 'true' : undefined" @change="setApproval(resource.id, resource.label, ($event.target as HTMLInputElement).checked)"></AcornSwitch><span>Require approval</span></AcornStack></label>
          <template v-else>{{ approvalOf(resource.id) ? "Required" : "Not required" }}</template>
        </template>
      </template>
    </AcornResourceAssignment>
    <AcornText role="status" aria-atomic="true" class="sr-only"><p>{{ statusLine }}</p></AcornText>
    <AcornConfirmationDialog :open="confirming" :final-focus-element="menuTrigger" @confirmation-action="confirmed">
      <section data-acorn-confirmation-dialog-content class="agents-dialog">
        <header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Remove all {{ noun.many }}?</h2></AcornHeading></header>
        <div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>{{ removeAllMessage }}</p></AcornText></AcornBox></div>
        <footer class="agents-dialog-actions">
          <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton>
          <AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Remove all</button></AcornButton>
        </footer>
      </section>
    </AcornConfirmationDialog>
  </AcornStack>
</template>

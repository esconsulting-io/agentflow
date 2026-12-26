<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import { holdStartupWhile, startupLoadingKey } from "../../composables/startup-readiness";
import { computed, inject, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, reactive, watch } from "vue";
import {
  AcornBadge, AcornBox, AcornButton, AcornCollection, AcornDataTable, AcornDialog, AcornInformationList,
  AcornMainContent, AcornPanel, AcornSplitLayout, AcornStack, AcornTable,
} from "@es-agentflow/acorn-ui-vue";
import type { AcornDataTableInstance, DataTableColumn, DataTableSort, DataTableValue, AcornCollectionRef, CollectionActionRequestDetail, CollectionValue, FilterSetChangeDetail, SplitLayoutElement, SplitResizeDetail } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../AcornTypography";
import AppIcon from "../AppIcon.vue";
import CollectionLoadingState from "../tables/CollectionLoadingState.vue";
import TableRecordIdentity from "../tables/TableRecordIdentity.vue";
import AgentLabLayout from "./AgentLabLayout.vue";
import ExperimentDetailWorkspace from "./ExperimentDetailWorkspace.vue";
import { useTruncatedTitle } from "./useTruncatedTitle";
import ExperimentSetupWorkspace from "./ExperimentSetupWorkspace.vue";
import { ExperimentUnavailable, seedFromSearch } from "../../lib/experiments";
import type { ExperimentFollowUp, ExperimentSession, ExperimentsRepository } from "../../lib/experiments";
import type { AgentLabSeedRequest } from '@es-agentflow/sdk';
import { labConversationPageSize, labDateLabel as dateLabel, labPath, visibleExperiments as filterExperiments, filteredConversations as filterConversations } from "../../lib/agent-lab";
import { choiceFilter, choicesValue, filterChoices } from "../../lib/collection-filters";
import type { Experiment, LabConversation, LabPage, LabRepository, LabRoute } from "../../lib/agent-lab";
import { routedViews } from "../../lib/routed-views";
import { retainScope } from "../../lib/workspace-scope";
import "./lab.css";

import type { SkillsRepository } from "../../lib/skills-repository";

const props = defineProps<{ route: LabRoute; repository: LabRepository | ExperimentsRepository; skillsRepository?: SkillsRepository; menuOpen: boolean }>();
const emit = defineEmits<{ navigate: [path: string, replace: boolean]; promoted: []; "open-navigation": [button: HTMLButtonElement] }>();
type LoadState = "idle" | "loading" | "ready" | "error";
const states = reactive<Record<LabPage, LoadState>>({ experiments: "idle", explorer: "idle" });
const experiments = shallowRef<Experiment[]>([]);
const conversations = shallowRef<LabConversation[]>([]);
const explorer = computed(() => props.route.page === "explorer");
const pageTitle = computed(() => explorer.value ? "Explorer" : "Experiments");
const selectedId = computed(() => props.route.recordId);
const query = computed(() => props.route.query);
const owner = computed(() => props.route.owner);
const feedback = computed(() => props.route.feedback);
const sortField = computed(() => props.route.sort);
const ascending = computed(() => props.route.ascending);
const state = computed(() => states[props.route.page]);
const catalogLoading = computed(() => state.value === "idle" || state.value === "loading");
const visibleExperiments = computed(() => filterExperiments(experiments.value, props.route));
const candidateLimit = 2;
const candidateList = shallowRef<Experiment | null>(null);
const candidateListOpen = ref(false);
const candidateListOpener = shallowRef<HTMLButtonElement | null>(null);
const candidateListTitle = ref<HTMLHeadingElement | null>(null);
const ExperimentTable = AcornDataTable as new () => AcornDataTableInstance<Experiment>;
const experimentColumns: DataTableColumn<Experiment>[] = [
  { id: "title", label: "Name", identity: true, sortable: true, value: item => item.title, minWidth: "11rem", responsivePriority: "primary" },
  { id: "type", label: "Comparison", value: item => item.type, minWidth: "9rem", responsivePriority: "secondary" },
  { id: "candidates", label: "Candidates", value: item => item.candidates, minWidth: "8.5rem", responsivePriority: "primary" },
  { id: "updated", label: "Updated", sortable: true, value: item => dateLabel(item.updated), minWidth: "9rem", responsivePriority: "primary" },
];
const experimentTable = computed<DataTableValue<Experiment>>(() => ({
  label: "Experiments", identitySize: "compact", captionVisibility: "visually-hidden", rows: visibleExperiments.value, columns: experimentColumns,
  rowKey: item => item.id, rowActivation: "request", selectedRowKey: selectedId.value?.trim() ? selectedId.value : null,
  rowDividers: "header-only", density: "compact",
  sort: { columnId: sortField.value, direction: ascending.value ? "asc" : "desc" }, responsive: "priority",
  result: catalogLoading.value ? { status: "loading", message: "Loading experiments…" } : { status: "ready" },
}));
const filteredConversations = computed(() => filterConversations(conversations.value, props.route));
const visibleConversations = computed(() => filteredConversations.value.slice(0, props.route.limit));
const explorerFilterFields = [
  choiceFilter("owner", "Owner", ["Maya Chen", "Jordan Lee", "Sam Rivera"].map(name => ({ id: name, label: name }))),
  choiceFilter("feedback", "Feedback", [
    { id: "positive", label: "Positive" }, { id: "negative", label: "Negative" }, { id: "none", label: "No feedback" },
  ]),
];
const experimentRepository = computed(() => "getExperiment" in props.repository ? props.repository : undefined);
const sourceSeed = computed(() => seedFromSearch(props.route.search));
const seedHandoff = computed(() => {
  const seed = sourceSeed.value;
  if (!seed || !experimentRepository.value?.executionUnavailable) return null;
  const sourceQuery = new URLSearchParams(props.route.search);
  const explorerSource = sourceQuery.get("source_chat_surface") === "explorer";
  for (const field of Object.keys(seed)) sourceQuery.delete(field);
  sourceQuery.delete("source_chat_surface");
  return {
    tenantPath: labPath(props.route, null, { scopeType: "tenant", scopeId: null }),
    reviewPath: explorerSource ? `/lab/explorer/c/${encodeURIComponent(seed.source_conversation_id)}?${sourceQuery}` : null,
  };
});
const isLive = computed(() => props.repository.mode === "live");
const runtimeSession = shallowRef<ExperimentSession | null>(null);
const detailState = ref<LoadState>("idle");
const setupOpen = ref(false);
const responseSource = shallowRef<{ seed: AgentLabSeedRequest; launcher: HTMLElement } | null>(null);
const pendingFollowUp = shallowRef<{ id: string; draft: ExperimentFollowUp; requested: boolean } | null>(null);
const repositoryVersion = ref(0);
const setupSeed = computed(() => responseSource.value?.seed ?? sourceSeed.value);
function seedKey(seed: AgentLabSeedRequest | null) {
  return JSON.stringify(seed && [seed.source_conversation_id, seed.source_assistant_part_id, seed.source_user_part_id, seed.source_agent_id]);
}
const setupKey = computed(() => `${repositoryVersion.value}:${seedKey(setupSeed.value)}`);
const detailFollowUp = computed(() => pendingFollowUp.value?.id === selectedId.value ? pendingFollowUp.value : null);
const setupWorkspace = ref<InstanceType<typeof ExperimentSetupWorkspace> | null>(null);
const createLauncher = ref<HTMLButtonElement | null>(null);
const selectedExperiment = computed(() => !explorer.value
  ? runtimeSession.value ?? (!isLive.value ? experiments.value.find(item => item.id === selectedId.value) ?? null : null)
  : null);
const editableDemo = computed(() => !isLive.value && selectedId.value?.startsWith("demo-"));
const independentDetail = computed(() => isLive.value || editableDemo.value);
const selectedConversation = computed(() => explorer.value ? conversations.value.find(item => item.id === selectedId.value) ?? null : null);
const { titleText, titleTruncated } = useTruncatedTitle(() => selectedConversation.value?.title);
const panelVisible = computed(() => selectedId.value !== null && state.value === "ready");
const experimentDetailOpen = computed(() => !explorer.value && Boolean(selectedId.value) && (independentDetail.value || panelVisible.value));
const rowsEmpty = computed(() => explorer.value ? !visibleConversations.value.length : !visibleExperiments.value.length);
const emptyCatalog = computed(() => state.value === "ready" && (explorer.value ? conversations.value.length : experiments.value.length) === 0);
const catalogLabel = computed(() => explorer.value ? "conversations" : "experiments");
const catalogResult = computed<CollectionValue["result"]>(() => state.value === "error" ? {
    state: "error", heading: `Couldn’t load ${catalogLabel.value}`, action: { id: "reload", label: `Reload ${catalogLabel.value}` },
  } : explorer.value && catalogLoading.value ? { state: "loading", heading: "Loading conversations…" }
    : emptyCatalog.value ? { state: "empty", heading: `No ${catalogLabel.value} yet`, description: explorer.value ? "Conversations will appear here when people start using your agents." : "Compare individual conversations here. To test an agent against expected answers, open Evaluations." }
    : state.value === "ready" && rowsEmpty.value ? {
      state: "no-results", heading: `No matching ${catalogLabel.value}`,
      description: explorer.value ? "Try different filters." : "Try a different name or candidate.",
      ...(explorer.value ? {} : { action: { id: "clear-search", label: "Reset search" } }),
    } : { state: "ready" });
const collectionValue = computed<CollectionValue>(() => ({
  title: pageTitle.value,
  headingLevel: 1,
  search: { query: query.value, label: "Search experiments", size: "md", disabled: state.value === "error" },
  primaryAction: {
    id: "create", label: "Create experiment", disabled: !experimentRepository.value || Boolean(experimentRepository.value.executionUnavailable),
    disabledReason: experimentRepository.value?.executionUnavailable || undefined,
  },
  result: catalogResult.value,
}));
const explorerCollectionValue = computed<CollectionValue>(() => ({
  title: pageTitle.value,
  headingLevel: 1,
  filterSet: {
    fields: explorerFilterFields, label: "Filter conversations", disabled: state.value !== "ready",
    value: { join: "and", items: [
      ...choicesValue("owner", owner.value === "all" ? [] : [owner.value]).items,
      ...choicesValue("feedback", feedback.value === "all" ? [] : [feedback.value]).items,
    ] },
  },
  result: catalogResult.value,
}));
const detailHeading = ref<HTMLHeadingElement | null>(null);
const collection = ref<AcornCollectionRef | null>(null);
const experimentWorkspace = ref<InstanceType<typeof ExperimentDetailWorkspace> | null>(null);
const conversationRows = ref<HTMLTableSectionElement | null>(null);
const selectedLink = shallowRef<HTMLElement | null>(null);
const splitSize = ref<number | null>(null);
const headingId = computed(() => setupOpen.value ? "experiment-setup-title" : experimentDetailOpen.value ? "experiment-detail-title" : "lab-page-title");
let closing = false;
let request: { page: LabPage; controller: AbortController } | null = null;
let alive = true;
let detailRequest: AbortController | null = null;
let activated = false;

async function loadExperiment(preserve = false) {
  detailRequest?.abort();
  if (!selectedId.value || explorer.value || !independentDetail.value || !experimentRepository.value) {
    runtimeSession.value = null;
    detailState.value = "idle";
    return;
  }
  const id = selectedId.value;
  const current = detailRequest = new AbortController();
  if (!preserve) {
    runtimeSession.value = null;
    detailState.value = "loading";
  }
  try {
    const result = await experimentRepository.value.getExperiment(id, current.signal);
    if (detailRequest !== current || current.signal.aborted) return;
    runtimeSession.value = result;
    detailState.value = "ready";
  } catch (error) {
    if (current.signal.aborted || detailRequest !== current) return;
    runtimeSession.value = null;
    detailState.value = error instanceof ExperimentUnavailable ? "ready" : "error";
  }
}
async function closeSetup() {
  setupOpen.value = false;
  const launcher = responseSource.value?.launcher;
  responseSource.value = null;
  if (sourceSeed.value) emit("navigate", withoutSeed(null), true);
  await nextTick();
  if (launcher?.isConnected) launcher.focus({ preventScroll: true });
  else if (createLauncher.value?.isConnected) createLauncher.value.focus();
  else collection.value?.element?.focusHeading();
  if (isLive.value) void load(true);
}
function openResponseSetup(seed: AgentLabSeedRequest, launcher: HTMLElement) {
  responseSource.value = { seed, launcher };
  setupOpen.value = true;
  void focusHeading();
}
function withoutSeed(id: string | null) {
  return labPath(props.route, id, {
    source_chat_surface: null,
    source_conversation_id: null, source_assistant_part_id: null, source_user_part_id: null, source_agent_id: null,
  });
}
function sessionChanged(session: ExperimentSession) {
  runtimeSession.value = session;
  detailState.value = "ready";
  if (!isLive.value || experiments.value.some(item => item.id === session.id)) {
    experiments.value = [session, ...experiments.value.filter(item => item.id !== session.id)];
  }
}
let hydratedSession: { id: string; repository: typeof experimentRepository.value } | null = null;
function sessionCreated(session: ExperimentSession, draft: ExperimentFollowUp | null) {
  pendingFollowUp.value = draft ? { id: session.id, draft, requested: false } : null;
  responseSource.value = null;
  setupOpen.value = false;
  detailRequest?.abort();
  detailRequest = null;
  hydratedSession = { id: session.id, repository: experimentRepository.value };
  runtimeSession.value = session;
  detailState.value = "ready";
  experiments.value = [session, ...experiments.value.filter(item => item.id !== session.id)];
  emit("navigate", withoutSeed(session.id), false);
}
function retainFollowUp(draft: ExperimentFollowUp) {
  if (detailFollowUp.value) pendingFollowUp.value = { ...detailFollowUp.value, draft, requested: true };
}
function finishFollowUp() {
  if (detailFollowUp.value) pendingFollowUp.value = null;
}
function refreshOnFocus() {
  if (!isLive.value || !activated || setupOpen.value || experimentWorkspace.value?.busy) return;
  void load(true);
  if (selectedId.value) void loadExperiment(detailState.value === "ready");
}

async function load(preserve = false) {
  if (request) {
    request.controller.abort();
    if (states[request.page] === "loading") states[request.page] = "idle";
  }
  const current = request = { page: props.route.page, controller: new AbortController() };
  if (!preserve) {
    states[current.page] = "loading";
    if (current.page === "experiments") experiments.value = []; else conversations.value = [];
  }
  try {
    const result = current.page === "experiments"
      ? await props.repository.listExperiments(current.controller.signal)
      : await ("listConversations" in props.repository ? props.repository.listConversations(current.controller.signal) : Promise.resolve([]));
    if (!alive || request !== current || current.controller.signal.aborted) return;
    if (current.page === "experiments") experiments.value = result as Experiment[]; else conversations.value = result as LabConversation[];
    states[current.page] = "ready";
  } catch {
    if (!alive || request !== current || current.controller.signal.aborted) return;
    states[current.page] = "error";
  }
}
async function focusHeading() {
  await nextTick();
  if (setupOpen.value) setupWorkspace.value?.focusHeading();
  else if (experimentDetailOpen.value) experimentWorkspace.value?.focusHeading();
  else if (panelVisible.value) detailHeading.value?.focus();
  else collection.value?.element?.focusHeading({ preventScroll: true });
}
function navigate(event: MouseEvent, path: string) {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
  event.preventDefault(); emit("navigate", path, false);
}
function recordPath(id: string) { return labPath(props.route, id); }
function openRecord(event: MouseEvent, id: string) {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
  selectedLink.value = event.currentTarget as HTMLElement;
  navigate(event, recordPath(id));
}
function activateRow(event: CustomEvent<{ id: string; row: HTMLTableRowElement }>) {
  event.preventDefault();
  selectedLink.value = event.detail.row;
  emit("navigate", recordPath(event.detail.id), false);
}
function remainingCandidates(row: Experiment) {
  return row.candidates.length - candidateLimit;
}
function openCandidateList(row: Experiment, event: MouseEvent) {
  if (!(event.currentTarget instanceof HTMLButtonElement)) return;
  candidateListOpener.value = event.currentTarget;
  candidateList.value = row;
  candidateListOpen.value = true;
}
function sortRequest(event: CustomEvent<DataTableSort | null>) {
  const value = event.detail;
  if (value && ["title", "updated"].includes(value.columnId)) sort(value.columnId);
}
async function closePanel() {
  closing = true;
  const target = selectedLink.value;
  emit("navigate", labPath(props.route, null), false);
  await nextTick();
  if (target?.isConnected) target.focus({ preventScroll: true });
  else if (explorer.value) collection.value?.element?.focusHeading({ preventScroll: true });
  else collection.value?.element?.focus({ preventScroll: true });
  selectedLink.value = null;
  closing = false;
}
function setQuery(value: string) { emit("navigate", labPath(props.route, props.route.recordId, { q: value || null }), true); }
async function clearSearch() { setQuery(""); await nextTick(); collection.value?.element?.focus(); }
function collectionAction(event: CustomEvent<CollectionActionRequestDetail>) {
  if (event.detail.id === "reload") void load();
  if (event.detail.id === "clear-search") void clearSearch();
  if (event.detail.id === "create" && experimentRepository.value && !experimentRepository.value.executionUnavailable) {
    createLauncher.value = document.activeElement instanceof HTMLButtonElement ? document.activeElement : null;
    setupOpen.value = true;
  }
}
function changeFilters(event: CustomEvent<FilterSetChangeDetail>) {
  const { value, validation } = event.detail;
  if (!validation.valid) return;
  emit("navigate", labPath(props.route, props.route.recordId, {
    owner: filterChoices(value, "owner")[0] ?? null,
    feedback: filterChoices(value, "feedback")[0] ?? null,
    limit: null,
  }), false);
}
async function clearFilters() {
  emit("navigate", labPath(props.route, props.route.recordId, { owner: null, feedback: null, limit: null }), false);
  await nextTick(); collection.value?.element?.focusHeading({ preventScroll: true });
}
function sort(field: string) {
  emit("navigate", labPath(props.route, props.route.recordId, { sort: field, direction: sortField.value === field && ascending.value ? "desc" : "asc" }), false);
}
async function loadMore() {
  const firstNewIndex = visibleConversations.value.length;
  const limit = Math.min(firstNewIndex + labConversationPageSize, filteredConversations.value.length);
  emit("navigate", labPath(props.route, props.route.recordId, { limit: String(limit) }), false);
  await nextTick(); conversationRows.value?.querySelectorAll<HTMLAnchorElement>("a")[firstNewIndex]?.focus();
}
function resize(event: CustomEvent<SplitResizeDetail>) {
  if (event.detail.phase !== "update") return;
  (event.currentTarget as SplitLayoutElement).primarySize = event.detail.primarySize;
  splitSize.value = event.detail.primarySize;
}
watch(() => props.repository, () => {
  repositoryVersion.value++;
  pendingFollowUp.value = null;
  hydratedSession = null;
  states.experiments = "idle";
  experiments.value = [];
  if (!explorer.value) void load();
});
watch(() => props.route.page, page => {
  if (request && request.page !== page && states[request.page] === "loading") {
    request.controller.abort(); states[request.page] = "idle"; request = null;
  }
  if (states[page] === "idle") void load();
}, { immediate: true });
watch([() => props.route.page, selectedId, experimentRepository, () => seedKey(sourceSeed.value)], () => {
  responseSource.value = null;
  setupOpen.value = !selectedId.value && !explorer.value && Boolean(sourceSeed.value) &&
    Boolean(experimentRepository.value?.getSeed && !experimentRepository.value.executionUnavailable);
  if (
    props.route.page === "experiments" &&
    hydratedSession &&
    selectedId.value === hydratedSession.id &&
    experimentRepository.value === hydratedSession.repository &&
    runtimeSession.value?.id === hydratedSession.id
  ) {
    hydratedSession = null;
    return;
  }
  hydratedSession = null;
  void loadExperiment();
}, { immediate: true });
watch([() => props.repository, () => props.route.search, explorer, experimentDetailOpen, setupOpen], () => {
  candidateListOpen.value = false;
});
const startupLoading = inject(startupLoadingKey, null);
watch([() => props.route.page, selectedId, () => detailState.value === "ready", () => state.value === "ready", () => startupLoading?.value], () => {
  if (startupLoading?.value) return;
  if (!closing) void focusHeading();
});
watch([pageTitle, selectedExperiment, selectedConversation], () => {
  document.title = `${selectedExperiment.value?.title ?? selectedConversation.value?.title ?? pageTitle.value} · AgentFlow`;
}, { immediate: true });
onMounted(() => {
  activated = true;
  window.addEventListener("focus", refreshOnFocus);
  void focusHeading();
});
onBeforeUnmount(() => {
  alive = false;
  window.removeEventListener("focus", refreshOnFocus);
  request?.controller.abort();
  detailRequest?.abort();
});
defineExpose({ focusHeading, headingId });
holdStartupWhile(() => catalogLoading.value || (Boolean(selectedId.value) && detailState.value === "loading"));
</script>

<template>
<AcornSplitLayout class="lab-split" :hidden="experimentDetailOpen || setupOpen" :view="panelVisible && explorer ? 'split' : 'primary'" :bounds="{ primaryMin: 540, companionMin: 440 }" :primary-size="splitSize" primary-label="Agent Lab catalog" companion-label="Selected record" @split-resize="resize" @split-dismiss-request="closePanel">
            <template #primary>
              <main class="lab-main" :aria-label="pageTitle">
                <AgentLabLayout active-page="experiments" :menu-open="menuOpen" :link="path => retainScope(path, route.search)"
                  @navigate="navigate" @open-navigation="$emit('open-navigation', $event)">
                    <AcornMainContent variant="constrained" :data-composition-type="routedViews.experiments.type"><AcornStack>
                      <AcornCollection v-if="explorer" id="lab-page-title" ref="collection" :value="explorerCollectionValue"
                        data-collection-search-omitted="The demo conversation catalog uses owner and feedback filters."
                        @collection-filter-change-request="changeFilters" @collection-clear-request="clearFilters"
                        @collection-action-request="collectionAction" @collection-row-activate-request="activateRow">
                        <AcornTable identity-size="compact" :hidden="state !== 'ready'"><table v-responsive-columns="tableColumns.conversations" aria-label="Conversations" class="lab-table">
                          <colgroup><col /><col class="lab-owner-column" /><col class="lab-agent-column" /><col class="lab-feedback-column" /><col class="lab-updated-column" /></colgroup>
                          <thead><tr><th scope="col">Conversation</th><th scope="col">Owner</th><th scope="col">Agent</th><th scope="col">Feedback</th><th scope="col">Updated</th></tr></thead>
                          <tbody ref="conversationRows"><tr v-for="item in visibleConversations" :key="item.id" :data-acorn-collection-row="item.id" :data-selected="selectedId === item.id ? 'true' : undefined"><th scope="row"><TableRecordIdentity :name="item.title" icon="page.agent" :href="recordPath(item.id)" :aria-current="selectedId === item.id ? 'true' : undefined" @activate="openRecord($event, item.id)" /></th><td>{{ item.owner }}</td><td>{{ item.agent }}</td><td>{{ item.feedback === 'None' ? 'No feedback' : item.feedback }}</td><td><time :datetime="item.updated">{{ dateLabel(item.updated) }}</time></td></tr></tbody>
                        </table></AcornTable>
                      </AcornCollection>
                      <AcornCollection v-else id="lab-page-title" ref="collection" :value="collectionValue"
                        @collection-query-request="setQuery($event.detail.query)"
                        @collection-clear-request="clearSearch"
                        @collection-action-request="collectionAction" @collection-row-activate-request="activateRow">
                        <!-- eslint-disable-next-line acorn/require-native-collection-filters -- The handoff links and availability notice leave the collection query unchanged. -->
                        <template v-if="seedHandoff || experimentRepository?.executionUnavailable" #filters><AcornStack>
                      <AcornBox v-if="seedHandoff">
                        <AcornStack>
                          <AcornHeading size="sm"><h3>Continue from the tenant workspace</h3></AcornHeading>
                          <AcornText size="sm"><p>Open the tenant workspace to use this conversation in a new experiment.</p></AcornText>
                          <div class="lab-toolbar">
                            <AcornButton variant="secondary" size="sm">
                              <a :href="seedHandoff.tenantPath" @click="navigate($event, seedHandoff.tenantPath)">Open tenant workspace</a>
                            </AcornButton>
                            <AcornButton v-if="seedHandoff.reviewPath" variant="ghost" size="sm">
                              <a :href="seedHandoff.reviewPath" @click="navigate($event, seedHandoff.reviewPath)">Back to conversation</a>
                            </AcornButton>
                          </div>
                        </AcornStack>
                      </AcornBox>
                      <AcornText v-else-if="experimentRepository?.executionUnavailable" size="sm" tone="secondary" role="status"><p>{{ experimentRepository.executionUnavailable }}</p></AcornText>
                      </AcornStack></template>
                      <ExperimentTable class="lab-experiments-table" :hidden="state === 'error'" :value="experimentTable" @data-table-row-activate-request="activateRow" @data-table-sort-request="sortRequest">
                        <template #header="{ column, sort: activeSort, requestSort }">
                          <button v-if="column.sortable" type="button" data-acorn-table-header-action :disabled="catalogLoading" @click="requestSort(activeSort?.columnId === column.id && activeSort.direction === 'asc' ? 'desc' : 'asc')">
                            {{ column.label }}<AppIcon :name="activeSort?.columnId === column.id ? activeSort.direction === 'asc' ? 'action.sort-asc' : 'action.sort-desc' : 'action.sort'" />
                          </button>
                          <span v-else>{{ column.label }}</span>
                        </template>
                        <template #cell="{ row, columnId, value }">
                          <TableRecordIdentity v-if="columnId === 'title'" :name="row.title" icon="page.experiments"
                            :href="recordPath(row.id)" :data-acorn-table-row-highlight="remainingCandidates(row) <= 0 ? '' : undefined"
                            :aria-current="selectedId === row.id ? 'true' : undefined" @activate="openRecord($event, row.id)" />
                          <time v-else-if="columnId === 'updated'" :datetime="row.updated">{{ value }}</time>
                          <div v-else-if="columnId === 'candidates'" class="lab-candidate-summary">
                            <ul v-if="row.candidates.length" class="lab-candidate-values" role="list">
                              <li v-for="(candidate, index) in row.candidates.slice(0, candidateLimit)" :key="index">
                                <AcornBadge variant="choice" overflow="wrap">{{ candidate }}</AcornBadge>
                              </li>
                            </ul>
                            <span v-else>—</span>
                            <AcornButton v-if="remainingCandidates(row) > 0" variant="ghost" size="sm">
                              <button type="button" aria-haspopup="dialog" :aria-label="`+${remainingCandidates(row)} more candidates for ${row.title}`"
                                @click.stop="openCandidateList(row, $event)">+{{ remainingCandidates(row) }} more</button>
                            </AcornButton>
                          </div>
                          <span v-else>{{ value }}</span>
                        </template>
                        <template #state="{ kind, message }">
                          <CollectionLoadingState v-if="kind === 'loading'" :message="message" />
                        </template>
                      </ExperimentTable>
                      </AcornCollection>
                      <AcornButton v-if="explorer && state === 'ready' && visibleConversations.length < filteredConversations.length" variant="secondary" size="sm"><button type="button" @click="loadMore">Load more conversations</button></AcornButton>
                    </AcornStack></AcornMainContent>
                </AgentLabLayout>
              </main>
            </template>
            <template #companion>
  <AcornPanel v-if="panelVisible && selectedConversation" id="lab-detail-panel" label="Conversation review" dismiss-action="close" dismiss-label="Close conversation" @panel-dismiss-request="closePanel">
    <AcornHeading size="sm" slot="header"><h2 ref="detailHeading" tabindex="-1"><span ref="titleText">{{ selectedConversation.title }}</span></h2></AcornHeading>
    <AcornBox><AcornStack>
      <AcornText v-if="titleTruncated" size="sm"><p class="lab-message-content">{{ selectedConversation.title }}</p></AcornText>
      <AcornText size="sm" tone="secondary"><p>Read-only conversation review. Existing feedback is shown with each response.</p></AcornText>
      <AcornInformationList><dl><div><dt>Owner</dt><dd>{{ selectedConversation.owner }}</dd></div><div><dt>Agent</dt><dd>{{ selectedConversation.agent }}</dd></div><div><dt>Updated</dt><dd>{{ dateLabel(selectedConversation.updated) }} ET</dd></div></dl></AcornInformationList>
      <section v-for="(turn, index) in selectedConversation.turns" :key="index" :aria-label="`Saved turn ${index + 1}`"><AcornStack>
        <AcornHeading size="sm"><h3>User</h3></AcornHeading>
        <AcornText size="sm"><p class="lab-message-content">{{ turn.prompt }}</p></AcornText>
        <section v-for="lane in turn.lanes" :key="lane.name" :aria-label="lane.name"><AcornStack>
          <AcornHeading size="sm"><h4>{{ lane.name }}</h4></AcornHeading>
          <AcornText size="sm"><p class="lab-message-content">{{ lane.error ?? lane.content }}</p></AcornText>
          <AcornText size="sm" tone="secondary"><p>{{ lane.feedback === 'None' ? 'No feedback' : `${lane.feedback} feedback` }}</p></AcornText>
        </AcornStack></section>
      </AcornStack></section>
    </AcornStack></AcornBox>
  </AcornPanel>
  <AcornPanel v-else-if="panelVisible && explorer" id="lab-detail-panel" label="Conversation review" dismiss-action="return" dismiss-label="Return to Explorer" @panel-dismiss-request="closePanel">
    <AcornHeading size="sm" slot="header"><h2 ref="detailHeading" tabindex="-1">Conversation unavailable</h2></AcornHeading>
  </AcornPanel>
</template>
</AcornSplitLayout>
<ExperimentDetailWorkspace v-if="experimentDetailOpen" :key="`${repositoryVersion}:${selectedId}`" ref="experimentWorkspace"
  :experiment="selectedExperiment" :experiments-path="labPath(route, null)" :session="runtimeSession" :repository="experimentRepository" :skills-repository="skillsRepository"
  :suspended="setupOpen" :follow-up="detailFollowUp?.draft" :follow-up-requested="detailFollowUp?.requested"
  @follow-up-requested="retainFollowUp" @follow-up-finished="finishFollowUp" @start-from-answer="openResponseSetup"
  :load-state="independentDetail ? detailState : 'ready'" :search="route.search" @retry="loadExperiment" @updated="sessionChanged" @promoted="emit('promoted')" @navigate="path => emit('navigate', path, false)" @close="closePanel" />
<ExperimentSetupWorkspace v-if="setupOpen && experimentRepository" :key="setupKey" ref="setupWorkspace"
  :repository="experimentRepository" :response-seed="setupSeed ?? undefined" @close="closeSetup" @created="sessionCreated" />
<Teleport v-if="candidateList" to="body">
  <AcornDialog :open="candidateListOpen" controlled body-scroll="content" :initial-focus-element="candidateListTitle"
    :final-focus-element="candidateListOpener" @dialog-open-change="!$event.detail.open && (candidateListOpen = false)">
    <section data-acorn-dialog-content>
      <header>
        <AcornHeading size="sm"><h2 ref="candidateListTitle" data-acorn-dialog-title tabindex="-1">Candidates for {{ candidateList.title }}</h2></AcornHeading>
      </header>
      <div data-acorn-dialog-body><AcornBox>
        <ol class="lab-candidate-list">
          <li v-for="(candidate, index) in candidateList.candidates" :key="index"><AcornText size="sm"><span>{{ candidate }}</span></AcornText></li>
        </ol>
      </AcornBox></div>
    </section>
  </AcornDialog>
</Teleport>
</template>

<script setup lang="ts">
import { useNarrowCollection } from "./useNarrowCollection";
import { evaluationTitle, setPurpose, setTitle } from "./evaluation-format";
import CollectionLoadingState from "../../tables/CollectionLoadingState.vue";
import { holdStartupWhile } from "../../../composables/startup-readiness";
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from "vue";
import { AcornBadge, AcornButton, AcornCheckbox, AcornCollection, AcornContentSection, AcornDataTable, AcornMainContent,
  AcornInlineAlert, AcornPageContent, AcornStack, AcornViewResult } from "@es-agentflow/acorn-ui-vue";
import type { AcornDataTableInstance, AcornPageContentRef, CollectionResult, CollectionValue, DataTableValue,
  ViewResultValue } from "@es-agentflow/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import TableRecordIdentity from "../../tables/TableRecordIdentity.vue";
import EvaluationResults from "./EvaluationResults.vue";
import EvaluationSetEditor from "./EvaluationSetEditor.vue";
import EvaluationSetup from "./EvaluationSetup.vue";
import CreateWorkspace from "../../CreateWorkspace.vue";
import { metricLabel, readable } from "./evaluation-format";
import { EvaluationQuestionSetError, evaluationsPath } from "../../../lib/evaluations/contracts";
import type { CatalogPage, EvaluationsRepository, QuestionSet, Report, Run, RunSummary, Viewer } from "../../../lib/evaluations/contracts";
import { EvaluationUnavailable } from "../../../lib/evaluations/sdk-repository";
import { canEditQuestionSet, evaluationLocation, runActive, updateEvaluationParams } from "../../../lib/evaluations/state";
import type { EvaluationParamChanges } from "../../../lib/evaluations/state";
import { routedViews } from "../../../lib/routed-views";
import { createVisibilityAwarePoller } from "../../../lib/query-cache";

const props = defineProps<{ repository: EvaluationsRepository; search: string; hash?: string; demo?: boolean;
  link: (path: string) => string; setActionsTarget?: HTMLElement | null; creationTarget?: HTMLElement | null }>();
const emit = defineEmits<{ adopted: [id: string]; navigate: [path: string, replace?: boolean] }>();
const route = computed(() => evaluationLocation(props.search, props.hash));
const pageContent = { title: "Evaluations", headingId: "evaluations-heading" } as const;
const tabs = Object.entries(routedViews.evaluations.tabs).map(([id, { label }]) => ({ id, label }));

const viewer = shallowRef<Viewer | null>(null);
const selection = ref<string[]>([]);
const creatingSet = ref(false), setup = shallowRef<{ source: Run | null; position?: number; holdout?: boolean } | null>(null);
const result = shallowRef<Run | null>(null), report = shallowRef<Report | null>(null), detail = shallowRef<QuestionSet | null>(null);
const resultError = ref(""), reportError = ref(""), viewerError = ref(false), updateNotice = ref(""), detailNotice = ref("");
const detailError = shallowRef<{ message: string; retry?: boolean } | null>(null);
const page = ref<AcornPageContentRef | null>(null);
const setupEditor = ref<InstanceType<typeof EvaluationSetup> | null>(null);
const newSetPage = ref<InstanceType<typeof CreateWorkspace> | null>(null);
const setEditor = ref<InstanceType<typeof EvaluationSetEditor> | null>(null);
const setHeadingId = "question-set-heading";
const newSetHeadingId = "new-question-set-heading";
const setupHeadingId = "evaluation-setup-heading";
const setHeading = ref<HTMLHeadingElement | null>(null);
const setSaveBar = ref<HTMLElement | null>(null);
const newSetActions = ref<HTMLElement | null>(null);
const newSetButton = ref<HTMLButtonElement | null>(null);
const setupLauncher = shallowRef<HTMLElement | null>(null);
const setOpener = shallowRef<{ id: string; element: HTMLElement } | null>(null);
const runOpener = shallowRef<{ id: string; target: "row" | "link" } | null>(null);
const runHeadingId = "evaluation-run-heading";
const setHistoryOwner = crypto.randomUUID();
const closingSet = ref(false);
const editorRevision = ref(0);
const lifetime = new AbortController();
let polledResultId: string | null = null;
const listPoller = createVisibilityAwarePoller({
  baseMs: 5000,
  maxMs: 5000,
  onPoll: async () => {
    if (lifetime.signal.aborted) return;
    await loadRuns();
  },
});
const resultPoller = createVisibilityAwarePoller({
  baseMs: 5000,
  maxMs: 5000,
  onPoll: async () => {
    if (lifetime.signal.aborted || !polledResultId) return;
    await loadResult(polledResultId, true);
  },
});
let resultRequest: AbortController | undefined, detailRequest: AbortController | undefined, reportRequest: AbortController | undefined;
onBeforeUnmount(() => {
  lifetime.abort();
  resultRequest?.abort(); detailRequest?.abort(); reportRequest?.abort();
  resultPoller.stop(); listPoller.stop(); polledResultId = null;
});

function href(changes: EvaluationParamChanges) {
  const params = updateEvaluationParams(route.value.params, changes);
  return evaluationsPath + (params.size ? "?" + params : "") + route.value.hash;
}
function change(changes: EvaluationParamChanges, replace = false) { emit("navigate", href(changes), replace); }
const resetReview = { review: null, run: null, runTab: null, questionView: null, questionOutcome: null, answer: null, candidate: null,
  status: null, verdict: null, question: null, q: null, outcome: null, failure: null, compare: null, attemptScope: null };
const runsPath = () => href({ ...resetReview, set: null, tab: null });
const openingRun = (id: string) => ({ ...resetReview, set: null, tab: null, run: id });
function followInApp(event: MouseEvent) {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return false;
  event.preventDefault();
  return true;
}
function selectTab(value: string | null) {
  if (!value || value === route.value.tab) return;
  requestLeave(() => {
    setup.value = null; creatingSet.value = false;
    change({ ...resetReview, set: null, tab: value === "runs" ? null : value });
  });
}
function showRun(id: string, target?: "row" | "link") {
  if (target) runOpener.value = { id, target };
  change(openingRun(id));
}
function followRun(event: MouseEvent, id: string) {
  if (followInApp(event)) requestLeave(() => showRun(id, "link"));
}
function showSet(id: string, opener: HTMLElement) {
  setOpener.value = { id, element: opener };
  const collectionUrl = window.location.href;
  change({ set: id, tab: "sets" });
  if (window.location.href !== collectionUrl && new URLSearchParams(window.location.search).get("set") === id) {
    window.history.replaceState({ ...window.history.state, evaluationSetDetail: setHistoryOwner }, "");
  }
}
function activateSet(event: Event) {
  const { id, row } = (event as CustomEvent<{ id: string; row: HTMLTableRowElement }>).detail;
  showSet(id, row);
}
function followSet(event: MouseEvent, id: string) {
  if (followInApp(event) && event.currentTarget instanceof HTMLElement) showSet(id, event.currentTarget);
}
function backToCollection(event: MouseEvent) {
  if (!followInApp(event)) return;
  if (route.value.run) requestLeave(() => emit("navigate", runsPath()));
  else if (!closingSet.value) requestLeave(closeSet);
}
function focusHeading() {
  if (creatingSet.value) newSetPage.value?.focusHeading();
  else if (setup.value) setupEditor.value?.focusHeading();
  else if (route.value.set) {
    setHeading.value?.focus({ preventScroll: true });
  } else {
    const runHeading = route.value.run && document.getElementById(runHeadingId);
    if (runHeading) runHeading.focus({ preventScroll: true });
    else page.value?.element?.focusHeading({ preventScroll: true });
  }
}
function restoreFocus(launcher: HTMLElement | null) {
  void nextTick(() => {
    if (launcher?.isConnected) launcher.focus({ preventScroll: true });
    if (!launcher || document.activeElement !== launcher) focusHeading();
  });
}
const requiresLeaveGuard = computed(() => !closingSet.value &&
  Boolean(setEditor.value?.requiresLeaveGuard || setupEditor.value?.requiresLeaveGuard));
function requestLeave(proceed: () => void) {
  const finish = () => {
    if (setup.value) closeSetup();
    proceed();
  };
  if (setEditor.value?.requiresLeaveGuard) setEditor.value.requestLeave(finish);
  else if (setupEditor.value?.requiresLeaveGuard) setupEditor.value.requestLeave(finish);
  else finish();
}

function catalog<T extends { id: string }>(read: (cursor: string | null, signal: AbortSignal) => Promise<CatalogPage<T>>, failure: string) {
  const rows = shallowRef<T[]>([]), known = shallowRef<ReadonlyMap<string, T>>(new Map());
  const loading = ref(false), hasNext = ref(false), loaded = ref(false), message = ref(""), unavailable = ref(false);
  const page = ref(1), failedPage = ref<number | null>(null);
  const cursors: (string | null)[] = [null];

  async function load(target = page.value) {
    const cursor = cursors[target - 1];
    if (loading.value || cursor === undefined) return;
    loading.value = true;
    message.value = "";
    failedPage.value = null;
    try {
      const result = await read(cursor, lifetime.signal);
      if (lifetime.signal.aborted) return;
      if ((cursors[target] ?? null) !== result.next) {
        cursors.splice(target);
        if (result.next !== null) cursors.push(result.next);
      }
      rows.value = result.rows;
      remember(result.rows);
      page.value = target;
      hasNext.value = result.next !== null;
      loaded.value = true;
      unavailable.value = false;
    } catch (error) {
      if (lifetime.signal.aborted) return;
      unavailable.value = error instanceof EvaluationUnavailable;
      if (unavailable.value) {
        rows.value = [];
        known.value = new Map();
        page.value = 1;
        hasNext.value = false;
        cursors.splice(1);
      }
      message.value = error instanceof EvaluationUnavailable ? error.message : failure;
      failedPage.value = target;
    } finally {
      loading.value = false;
    }
  }

  function remember(items: readonly T[]) {
    known.value = new Map([...known.value, ...items.map(item => [item.id, item] as const)]);
  }

  function update(row: T) {
    if (rows.value.some(item => item.id === row.id)) rows.value = rows.value.map(item => item.id === row.id ? row : item);
    else if (page.value === 1) rows.value = [row, ...rows.value];
    remember([row]);
  }

  return {
    rows, known, loading, hasNext, loaded, message, unavailable, page, load, update, remember,
    reload: () => load(failedPage.value ?? page.value),
  };
}

const runsCatalog = catalog(props.repository.runs, "Couldn’t load evaluation runs.");
const setsCatalog = catalog(props.repository.sets, "Couldn’t load question sets.");
const setNames = computed(() => new Map([...setsCatalog.known.value].map(([id, set]) => [id, setTitle(set)])));
const { rows: runs, loading: runsLoading, loaded: runsLoaded, message: runsError, unavailable: runsUnavailable, load: loadRuns } = runsCatalog;
const { rows: sets, loading: setsLoading, loaded: setsLoaded, message: setsError, unavailable: setsUnavailable, load: loadSets, update: updateSet } = setsCatalog;
const runSearch = computed(() => route.value.params.get("runSearch") ?? "");
const setSearch = computed(() => route.value.params.get("setSearch") ?? "");
function owner(id: string | null) { return id === null ? "Built-in" : id === viewer.value?.userId ? "You" : id; }
function creatorName(set: QuestionSet) {
  if (set.source === "packaged") return "Built-in";
  if (set.owner_user_id === viewer.value?.userId) return "You";
  const profile = set.owner_principal;
  return profile?.principal_id === set.owner_user_id && typeof profile.display_name === "string"
    ? profile.display_name.trim() || "Creator unavailable" : "Creator unavailable";
}
const filteredRuns = computed(() => runs.value.filter(row => [row.name, row.name && evaluationTitle(row.name), row.first_question, row.status, row.owner_user_id,
  ...row.question_set_ids.map(id => setsCatalog.known.value.get(id)?.name ?? id)].some(value => value?.toLowerCase().includes(runSearch.value.trim().toLowerCase()))));
const filteredSets = computed(() => sets.value.filter(set => [set.name, setTitle(set), setPurpose(set), creatorName(set)].some(value => value.toLowerCase().includes(setSearch.value.trim().toLowerCase()))));
const setReturnFocus = computed(() => {
  const opener = setOpener.value;
  return opener && filteredSets.value.some(set => set.id === opener.id) ? opener.element : newSetButton.value;
});
function catalogFeedback<T extends { id: string }>(source: ReturnType<typeof catalog<T>>, label: string): ViewResultValue {
  if (source.unavailable.value) return { state: "unavailable", heading: source.message.value };
  if (source.message.value) return {
    state: "error", heading: source.message.value, retainContent: source.loaded.value,
    action: { label: `Retry ${label}` },
  };
  return { state: "ready" };
}

function catalogResult<T extends { id: string }>(source: ReturnType<typeof catalog<T>>, matches: readonly T[], label: string, query: string): CollectionResult {
  if (!source.loaded.value) return { state: "ready" };
  if (matches.length) return { state: "ready" };
  if (source.rows.value.length || query.trim()) return {
    state: "no-results", heading: `No matching ${label}`,
    description: source.page.value > 1 || source.hasNext.value ? "Try a different search or check another page." : "Try a different search.",
  };
  return { state: "empty", heading: label === "runs" ? "No evaluation runs yet" : "No question sets yet" };
}

function configureCollection<T extends { id: string }>(title: string, label: string, source: ReturnType<typeof catalog<T>>, query: string, matches: readonly T[]): CollectionValue {
  return {
    title, placement: "embedded", header: "hidden", headingLevel: 1, result: catalogResult(source, matches, label, query),
    search: { label: `Search ${label}${source.page.value > 1 || source.hasNext.value ? " on this page" : ""}`, query },
    showClearFilters: false,
    pagination: { page: source.page.value, hasNext: source.hasNext.value, busy: source.loading.value },
  };
}

const runCollection = computed(() => configureCollection("Evaluation runs", "runs", runsCatalog, runSearch.value, filteredRuns.value));
const setCollection = computed(() => configureCollection("Saved question sets", "question sets", setsCatalog, setSearch.value, filteredSets.value));
const runFeedback = computed(() => catalogFeedback(runsCatalog, "runs"));
const setFeedback = computed(() => catalogFeedback(setsCatalog, "question sets"));
const resultFeedback = computed<ViewResultValue>(() => {
  if (resultError.value) return {
    state: "error", heading: resultError.value, retainContent: Boolean(result.value),
    ...(route.value.run ? { action: { label: "Reload run details" } } : {}),
  };
  return result.value ? { state: "ready" } : { state: "loading", heading: "Loading evaluation results…" };
});
function reloadResult() {
  if (route.value.run) void loadResult(route.value.run, Boolean(result.value));
}

const RunTable = AcornDataTable as new () => AcornDataTableInstance<RunSummary>;
const SetTable = AcornDataTable as new () => AcornDataTableInstance<QuestionSet>;
const runTable = computed<DataTableValue<RunSummary>>(() => ({
  label: "Evaluation runs", rows: filteredRuns.value, rowKey: row => row.id, rowActivation: "request",
  rowDividers: "header-only",
  identitySize: "compact", captionVisibility: "visually-hidden", responsive: "priority",
  result: runsLoaded.value ? { status: "ready" } : { status: "loading", message: "Loading runs…" },
  emptyMessage: runSearch.value ? "No matching runs" : "No evaluation runs yet",
  columns: [
    { id: "run", label: "Evaluation", value: row => row.name ? evaluationTitle(row.name) : row.first_question ?? row.id, identity: true, responsivePriority: "primary", minWidth: "13rem" },
    { id: "created", label: "Created", value: row => new Date(row.created_at).toLocaleDateString(), minWidth: "8rem", responsivePriority: "secondary" },
    { id: "owner", label: "Launched by", value: row => owner(row.owner_user_id), responsivePriority: "secondary" },
    { id: "progress", label: "Attempts completed", value: row => `${row.completed_candidate_attempt_count} / ${row.candidate_attempt_count}`, alignment: "end", responsivePriority: "secondary" },
    { id: "cost", label: "Cost", value: row => metricLabel(row.total_cost), alignment: "end", responsivePriority: "secondary" },
    { id: "elapsed", label: "Execution time", value: row => metricLabel(row.total_execution_time), alignment: "end", responsivePriority: "secondary" },
    { id: "status", label: "Status", value: row => readable(row.status), responsivePriority: "primary", width: "1%" },
  ],
}));
const selectionPurpose = computed(() => {
  const first = setsCatalog.known.value.get(selection.value[0] ?? "");
  return first && setPurpose(first);
});
const { collectionHost, narrow } = useNarrowCollection();
const setTable = computed<DataTableValue<QuestionSet>>(() => ({
  label: "Question sets", rows: filteredSets.value, rowKey: row => row.id, rowActivation: "request", identitySize: "compact", captionVisibility: "visually-hidden", responsive: "priority",
  rowDividers: "header-only",
  result: setsLoaded.value ? { status: "ready" } : { status: "loading", message: "Loading question sets…" },
  emptyMessage: setSearch.value ? "No matching question sets" : "No question sets yet",
  columns: [
    { id: "select", label: "Select", value: row => row.id, responsivePriority: "primary", width: "1%" },
    { id: "name", label: "Name", value: row => setTitle(row), identity: true, responsivePriority: "primary", minWidth: "11rem" },
    ...narrow.value ? [] : [{ id: "purpose", label: "Evaluates", value: setPurpose, responsivePriority: "primary" as const }],
    { id: "owner", label: "Creator", value: creatorName, responsivePriority: "secondary" },
    { id: "questions", label: "Questions", value: row => row.questions.length, alignment: "end", responsivePriority: "secondary" },
  ],
}));

const resultName = computed(() => {
  if (!result.value) return "";
  const summary = runsCatalog.known.value.get(result.value.id);
  const name = result.value.name ?? summary?.name;
  if (name) return evaluationTitle(name);
  const existing = summary?.first_question;
  if (props.demo && result.value.id === "demo-onboarding") return existing ?? "Support onboarding";
  const names = result.value.question_set_ids.flatMap(id => setNames.value.get(id) ?? []);
  return names.length ? names.join(", ") : existing ?? result.value.questions[0]?.turns[0]?.question ?? "Evaluation";
});
const recordHeader = computed(() => {
  if (setup.value || creatingSet.value) return null;
  if (route.value.run) return {
    headingId: runHeadingId,
    title: resultName.value || catalogRunName(route.value.run),
    parentLabel: "Runs",
    parentPath: runsPath(),
    titleInPage: true,
  };
  if (!route.value.set) return null;
  const set = detail.value ?? setsCatalog.known.value.get(route.value.set);
  return {
    headingId: setHeadingId,
    title: set ? setTitle(set, setEditor.value?.draftName || set.name) : "Question set",
    parentLabel: "Question sets",
    parentPath: href({ set: null, tab: "sets" }),
    titleInPage: true,
    actionsInHeader: true,
  };
});
function catalogRunName(id: string) {
  const row = runsCatalog.known.value.get(id);
  return row?.name ? evaluationTitle(row.name) : row?.first_question ?? "Evaluation run";
}
const headingId = computed(() => creatingSet.value ? newSetHeadingId : setup.value ? setupHeadingId
  : recordHeader.value?.headingId ?? pageContent.headingId);
defineExpose({ focusHeading, headingId, requiresLeaveGuard, requestLeave, recordHeader, backToCollection, creationOpen: creatingSet });
function scheduleRunList() {
  if (!props.demo && route.value.tab === "runs" && runs.value.some(row => row.status === "running" || row.status === "queued")) {
    listPoller.start();
  } else {
    listPoller.stop();
  }
}
watch([runs, () => route.value.tab], scheduleRunList);
function scheduleResult(run: Run) {
  if (!props.demo && runActive(run) && route.value.run === run.id) {
    polledResultId = run.id;
    resultPoller.start();
  } else {
    polledResultId = null;
    resultPoller.stop();
  }
}
async function loadReport(run: Run, quiet = false) {
  reportRequest?.abort();
  const controller = new AbortController();
  reportRequest = controller;
  const signal = AbortSignal.any([lifetime.signal, controller.signal]);
  if (!quiet) reportError.value = "";
  try {
    const updated = await props.repository.report(run, signal);
    if (!signal.aborted && route.value.run === run.id) { report.value = updated; reportError.value = ""; }
  } catch {
    if (!signal.aborted && route.value.run === run.id) reportError.value = "Couldn’t load the comparison report.";
  }
}
async function loadResult(id: string, quiet = false) {
  resultPoller.stop(); polledResultId = null;
  resultRequest?.abort();
  const controller = new AbortController();
  resultRequest = controller;
  const signal = AbortSignal.any([lifetime.signal, controller.signal]);
  if (!quiet) { result.value = null; report.value = null; }
  resultError.value = "";
  try {
    const run = await props.repository.run(id, signal);
    if (signal.aborted || route.value.run !== id) return;
    result.value = run;
    void loadReport(run, quiet);
    scheduleResult(run);
    if (!quiet) void nextTick(focusHeading);
  } catch (error) {
    if (signal.aborted || route.value.run !== id) return;
    resultError.value = error instanceof EvaluationUnavailable ? error.message : quiet ? "Couldn’t update the run status." : "Run unavailable or you don’t have access.";
    if (quiet && result.value) scheduleResult(result.value);
  }
}
async function loadDetail(id: string) {
  detailRequest?.abort();
  const controller = new AbortController();
  detailRequest = controller;
  const signal = AbortSignal.any([lifetime.signal, controller.signal]);
  detail.value = null;
  detailError.value = null;
  try {
    const set = await props.repository.questionSet(id, signal);
    if (!signal.aborted && route.value.set === id) detail.value = set;
  } catch (error) {
    if (signal.aborted || route.value.set !== id) return;
    if (error instanceof EvaluationQuestionSetError && error.reason === "missing") {
      detailError.value = { message: "Question set not found." };
    } else if (error instanceof EvaluationQuestionSetError && error.reason === "access") {
      detailError.value = { message: "You don’t have access to this question set." };
    } else if (error instanceof EvaluationUnavailable) {
      detailError.value = { message: error.message };
    } else {
      detailError.value = { message: "Couldn’t load the question set.", retry: true };
    }
  }
}
function retryDetail() {
  if (!route.value.set || !detailError.value) return;
  setHeading.value?.focus({ preventScroll: true });
  void loadDetail(route.value.set);
}
async function loadViewer() {
  try { viewer.value = await props.repository.viewer(lifetime.signal); viewerError.value = false; }
  catch { if (!lifetime.signal.aborted) viewerError.value = true; }
}
watch(() => route.value.tab, tab => {
  if (tab === "runs" && !runsLoaded.value) void loadRuns();
  if (tab !== "runs" && !setsLoaded.value) void loadSets();
}, { immediate: true });
watch(() => route.value.run, (id, previous) => {
  resultPoller.stop(); polledResultId = null;
  resultRequest?.abort(); reportRequest?.abort();
  result.value = null; report.value = null; reportError.value = ""; resultError.value = "";
  setup.value = null; creatingSet.value = false;
  if (id) void loadResult(id);
  else if (previous && route.value.tab === "runs") {
    void loadRuns();
    void nextTick(() => {
      const opener = runOpener.value;
      const row = opener?.id === previous && page.value?.element?.querySelector<HTMLElement>(`[data-acorn-data-table-row="${CSS.escape(previous)}"]`);
      const target = row && (opener?.target === "link" ? row.querySelector("a") : row);
      if (target) target.focus();
      else focusHeading();
    });
  }
}, { immediate: true });
watch(() => route.value.set, (id, previous) => {
  detailRequest?.abort();
  detail.value = null; detailError.value = null; detailNotice.value = "";
  closingSet.value = false;
  if (id) {
    updateNotice.value = "";
    if (id !== setOpener.value?.id) setOpener.value = null;
    creatingSet.value = false;
    void loadDetail(id);
    void nextTick(focusHeading);
  } else if (previous && route.value.tab === "sets") {
    void nextTick(() => {
      const opener = setReturnFocus.value;
      if (opener?.isConnected) opener.focus();
      else focusHeading();
    });
  }
}, { immediate: true });
onMounted(() => { void loadViewer(); });
function beginSetup(launcher: HTMLElement | null, source: Run | null = null, position?: number, holdout = false) {
  setupLauncher.value = launcher;
  setup.value = { source, position, holdout };
  void nextTick(focusHeading);
}
function closeSetup() {
  setup.value = null;
  restoreFocus(setupLauncher.value);
  setupLauncher.value = null;
}
function repeatRun(position: number | undefined, launcher: HTMLElement | null, holdout?: boolean) {
  if (result.value) beginSetup(launcher, result.value, position, holdout);
}
const runTones = { completed: "success", failed: "danger", running: "info", queued: "neutral", cancelled: "neutral" } as const;
function createSet() {
  creatingSet.value = true;
  void nextTick(focusHeading);
}
function closeSet() {
  if (creatingSet.value) {
    creatingSet.value = false;
    restoreFocus(setup.value ? null : newSetButton.value);
    return;
  }
  if (route.value.set) {
    if (window.history.state?.evaluationSetDetail === setHistoryOwner) {
      closingSet.value = true;
      window.history.back();
    } else {
      change({ set: null, tab: "sets" }, true);
    }
  } else focusHeading();
}
function checkQuestionSetList() {
  closeSet();
  void loadSets(1);
}
function reloadSavedSet(set: QuestionSet) {
  updateSet(set);
  if (route.value.set === set.id) {
    detail.value = set;
    editorRevision.value++;
    setHeading.value?.focus();
  } else {
    closeSet();
    void loadSets();
  }
}
function questionSaved(set: QuestionSet) {
  if (route.value.set !== set.id) return;
  detail.value = set;
  updateSet(set);
}
function savedSet(set: QuestionSet) {
  if (creatingSet.value && setupEditor.value) {
    setupEditor.value.addSet(set.id);
    closeSet();
  } else if (route.value.set === set.id) {
    detailNotice.value = "Question set saved.";
    reloadSavedSet(set);
  } else {
    updateSet(set);
    if (creatingSet.value) closeSet();
    change({ tab: "sets", set: set.id }, Boolean(route.value.set));
  }
  void loadSets();
}
function deletedSet(id: string) {
  sets.value = sets.value.filter(item => item.id !== id);
  const known = new Map(setsCatalog.known.value);
  known.delete(id);
  setsCatalog.known.value = known;
  selection.value = selection.value.filter(item => item !== id);
  updateNotice.value = "Question set deleted.";
  closeSet();
  void loadSets();
}
function changed(run: Run) {
  if (run.id !== route.value.run) { showRun(run.id); return; }
  resultRequest?.abort();
  result.value = run;
  void loadReport(run, true);
  scheduleResult(run);
}
function launched(run: Run) {
  setup.value = null;
  showRun(run.id);
  void loadRuns();
}
holdStartupWhile(() => runsLoading.value || setsLoading.value
  || Boolean(route.value.run && !result.value && !resultError.value)
  || Boolean(route.value.set && !detail.value && !detailError.value));
</script>

<template>
  <main v-show="!creatingSet" class="evaluations-workspace" :class="{ 'question-set-workspace': route.set }" :aria-labelledby="headingId">
    <AcornPageContent v-if="!route.run" v-show="!route.set && !setup" ref="page" :value="pageContent" :tabs="tabs" :active-tab="route.tab" :data-composition-type="routedViews.evaluations.type"
          tabs-label="Evaluation sections" activation-mode="manual" @tabs-change-request="selectTab($event.detail.value)">
          <template #title-actions="{ activeTab }">
            <AcornButton v-if="activeTab === 'runs' && !runsUnavailable" variant="primary">
              <button type="button" @click="beginSetup($event.currentTarget as HTMLButtonElement)"><AppIcon name="action.add" data-acorn-button-icon="start" />New evaluation</button>
            </AcornButton>
            <AcornButton v-else-if="activeTab === 'sets' && !setsUnavailable && viewer" variant="primary">
              <button ref="newSetButton" type="button" @click="createSet"><AppIcon name="action.add" data-acorn-button-icon="start" />New question set</button>
            </AcornButton>
          </template>
          <template #default="{ tab }">
            <template v-if="tab === route.tab">
              <AcornViewResult v-if="tab === 'runs'" :value="runFeedback" @view-result-action-request="runsCatalog.reload">
                <AcornCollection ref="collectionHost" :value="runCollection" @collection-query-request="change({ runSearch: $event.detail.query || null }, true)"
                  @collection-clear-request="change({ runSearch: null }, true)" @pagination-page-request="loadRuns($event.detail.page)">
                  <RunTable :value="runTable" @data-table-row-activate-request.prevent="showRun(String($event.detail.id), 'row')">
                      <template #cell="{row,column,columnId,value}">
                        <TableRecordIdentity v-if="columnId === 'run'" :name="String(value)" :icon="narrow ? undefined : 'page.evaluations'"
                          data-acorn-table-row-highlight :href="link(href(openingRun(row.id)))" @activate="followRun($event, row.id)">
                          <template v-if="narrow" #label><AcornText><span class="record-name">{{ value }}</span></AcornText></template>
                        </TableRecordIdentity>
                        <AcornBadge v-else-if="columnId === 'status'" size="sm" data-table-badge-typography="intrinsic" :tone="runTones[row.status]">{{ value }}</AcornBadge>
                        <AcornText v-else><span :data-acorn-table-numeric="column.alignment === 'end' ? '' : undefined">{{ value }}</span></AcornText>
                      </template>
                      <template #state="{ kind, message }"><CollectionLoadingState v-if="kind === 'loading'" :message="message" /></template>
                    </RunTable>
                </AcornCollection>
              </AcornViewResult>
              <AcornStack v-else-if="tab === 'sets'">
                <AcornText v-if="updateNotice" size="sm" role="status"><p>{{ updateNotice }}</p></AcornText>
                <AcornViewResult v-if="viewerError"
                  :value="{ state: 'error', heading: 'Couldn’t verify who can edit question sets.', action: { label: 'Retry access check' } }"
                  @view-result-action-request="loadViewer" />
                <AcornViewResult :value="setFeedback" @view-result-action-request="setsCatalog.reload">
                  <AcornStack>
                    <AcornButton v-if="selection.length" variant="secondary" size="sm"><button type="button" @click="beginSetup($event.currentTarget as HTMLButtonElement)">Run selected ({{ selection.length }})</button></AcornButton>
                    <AcornCollection ref="collectionHost" :value="setCollection" @collection-query-request="change({ setSearch: $event.detail.query || null }, true)"
                      @collection-clear-request="change({ setSearch: null }, true)" @pagination-page-request="loadSets($event.detail.page)">
                      <SetTable :value="setTable" @data-table-row-activate-request.prevent="activateSet">
                      <template #cell="{row,columnId,value}">
                        <AcornCheckbox v-if="columnId === 'select'" size="sm"><label><input v-model="selection" type="checkbox" :disabled="!!selectionPurpose && selectionPurpose !== setPurpose(row)" :value="row.id" :aria-label="`Select ${setTitle(row)}`"></label></AcornCheckbox>
                        <template v-else-if="columnId === 'name'">
                          <TableRecordIdentity :name="String(value)" :icon="narrow ? undefined : 'page.knowledge-bases'"
                          :href="link(href({ set: row.id, tab: 'sets' }))" @activate="followSet($event, row.id)">
                            <template v-if="narrow" #label><AcornText><span class="record-name">{{ value }}</span></AcornText></template>
                          </TableRecordIdentity>
                          <AcornText v-if="narrow" tone="secondary" size="sm"><span>{{ setPurpose(row) }}</span></AcornText>
                        </template>
                        <AcornText v-else size="sm"><span :data-acorn-table-numeric="columnId === 'questions' ? '' : undefined">{{ value }}</span></AcornText>
                      </template>
                      <template #state="{ kind, message }"><CollectionLoadingState v-if="kind === 'loading'" :message="message" /></template>
                    </SetTable>
                    </AcornCollection>
                  </AcornStack>
                </AcornViewResult>
              </AcornStack>
            </template>
          </template>
    </AcornPageContent>
    <EvaluationResults v-else-if="result" :key="result.id" :covered="!!setup" :repository="repository" :run="result"
      :report="report" :report-error="reportError" :params="route.params" :set-names="setNames" :viewer="viewer" :link="link"
      :page-content="{ title: resultName, headingId: runHeadingId }" :result-feedback="resultFeedback"
      @adopted="$emit('adopted', $event)" @reload="reloadResult" @params="change" @navigate="$emit('navigate', $event)"
      @refresh="loadReport(result)" @repeat="repeatRun" @changed="changed" />
    <AcornPageContent v-else-if="recordHeader" :value="{ title: recordHeader.title, headingId: runHeadingId }"
      class="evaluation-results-page" :data-composition-type="routedViews.evaluationRun.type">
      <AcornViewResult :value="resultFeedback" @view-result-action-request="reloadResult" />
    </AcornPageContent>
    <div v-if="setup" class="evaluation-setup-page">
      <EvaluationSetup ref="setupEditor" :heading-id="setupHeadingId" :repository="repository"
        :selected="detail && route.set ? [detail.id] : selection" :source="setup.source" :holdout="setup.holdout" :position="setup.position"
        @create-set="createSet" @close="closeSetup" @launched="launched" @sets-loaded="setsCatalog.remember" />
    </div>
    <div v-if="route.set && recordHeader" class="question-set-page" :data-composition-type="routedViews.evaluationQuestionSet.type">
      <AcornMainContent width="constrained">
        <AcornStack>
          <AcornContentSection layout="stacked" body-surface="plain">
            <AcornHeading slot="heading" size="xl"><h1 :id="setHeadingId" ref="setHeading" tabindex="-1">{{ recordHeader.title }}</h1></AcornHeading>
            <AcornText v-if="detail?.questions[0]?.turns[0]?.review_split" size="sm" tone="secondary"><p>{{ setPurpose(detail) }}</p></AcornText>
            <AcornButton v-if="detail?.holdout_set_id" variant="secondary" size="sm">
              <a :href="link(href({ set: detail.holdout_set_id, tab: 'sets' }))" @click="followSet($event, detail.holdout_set_id)">View held-out questions</a>
            </AcornButton>
            <AcornText v-if="detailNotice" size="sm" role="status"><p>{{ detailNotice }}</p></AcornText>
          </AcornContentSection>
          <EvaluationSetEditor v-if="detail" ref="setEditor" :can-copy="!!viewer" @check-catalog="checkQuestionSetList" :key="`${detail.id}:${editorRevision}`" :repository="repository" :set="detail"
            @run="beginSetup($event)" :creator="creatorName(detail)" :save-bar-target="setSaveBar" :detail-heading="setHeading" :actions-target="setActionsTarget"
            :editable="canEditQuestionSet(detail, viewer)" @saved="savedSet" @question-saved="questionSaved" @deleted="deletedSet" @reloaded="reloadSavedSet" />
          <AcornInlineAlert v-else-if="detailError" tone="danger" announcement="polite">
            <div data-acorn-inline-alert-message><p>{{ detailError.message }}</p></div>
            <div v-if="detailError.retry" data-acorn-inline-alert-actions>
              <AcornButton variant="secondary" size="sm"><button type="button" @click="retryDetail">Retry question set</button></AcornButton>
            </div>
          </AcornInlineAlert>
          <AcornContentSection v-else body-surface="plain">
            <AcornViewResult :value="{ state: 'loading', heading: 'Loading question set…' }" />
          </AcornContentSection>
        </AcornStack>
      </AcornMainContent>
      <div ref="setSaveBar" class="question-set-save"></div>
    </div>
  </main>
  <Teleport v-if="creatingSet" :to="creationTarget ?? 'body'" :disabled="!creationTarget">
    <CreateWorkspace ref="newSetPage" title="New question set" title-in-content :heading-id="newSetHeadingId"
      dismiss-label="Close question set creation" @close="setEditor?.requestLeave(closeSet)">
      <EvaluationSetEditor ref="setEditor" :repository="repository" :set="null" :create-actions-target="newSetActions"
        :editable="!!viewer" @close="closeSet" @check-catalog="checkQuestionSetList" @saved="savedSet" @reloaded="reloadSavedSet" />
      <template #actions><div ref="newSetActions" slot="footer"></div></template>
    </CreateWorkspace>
  </Teleport>
</template>
<style scoped>
.evaluations-workspace { display: grid; min-block-size: 0; min-inline-size: 0; block-size: 100%; inline-size: 100%; }
.evaluation-setup-page { display: grid; min-block-size: 0; min-inline-size: 0; }
.question-set-workspace { display: grid; block-size: auto; min-block-size: 100%; }
.question-set-page { display: grid; grid-template-rows: minmax(0, 1fr) auto; min-inline-size: 0; }
.question-set-save { position: sticky; inset-block-end: 0; }
.evaluation-results-page { min-block-size: 0; overflow: auto; }
.record-name, :global(#evaluation-run-heading) {
  white-space: normal;
  overflow-wrap: anywhere;
}
</style>

<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../../tables/responsive-columns';
import { holdStartupWhile, startupLoadingKey } from "../../../composables/startup-readiness";
import { computed, inject, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from "vue";
import {
  AcornBadge, AcornCollection,
  AcornMainContent, AcornSplitLayout, AcornStack, AcornTable,
} from "@esconsulting-io/acorn-ui-vue";
import type { AcornCollectionRef, AcornMainContentRef, AcornSplitLayoutRef, CollectionActionRequestDetail, CollectionQueryRequestDetail, CollectionResult, CollectionRowActivateRequestDetail, CollectionValue, FilterSetChangeDetail, SplitLayoutElement, SplitResizeDetail } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../../AcornTypography";
import AppIcon from "../../AppIcon.vue";
import ReadFailureAlert from "../../ReadFailureAlert.vue";
import CollectionLoadingState from "../../tables/CollectionLoadingState.vue";
import TableRecordIdentity from "../../tables/TableRecordIdentity.vue";
import AgentLabLayout from "../AgentLabLayout.vue";
import ExplorerReviewPanel from "./ExplorerReviewPanel.vue";
import {
  ExplorerAccessError, ExplorerUnavailableError, explorerSourceScope,
  type ExplorerAuthority, type ExplorerDetail, type ExplorerPosition, type ExplorerRepository, type ExplorerRow, type ExplorerTopic,
} from "../../../lib/admin-explorer";
import { explorerFilterKeys, explorerOwnerId, explorerPath, type ExplorerRoute, type ExplorerSort } from "../../../lib/admin-explorer-route";
import { labConversationPageSize, labDateLabel } from "../../../lib/agent-lab";
import { retryRead } from "../../../lib/read-recovery";
import { choiceFilter, choicesValue, filterChoices } from "../../../lib/collection-filters";
import { routedViews } from "../../../lib/routed-views";
import { directScopeOptions, retainScope, type ScopeDirectory, type WorkspaceContext } from "../../../lib/workspace-scope";
import "../lab.css";

const props = defineProps<{
  route: ExplorerRoute; repository: ExplorerRepository | null; scopeLabel?: string; menuOpen: boolean;
  context: WorkspaceContext; scopeDirectory: ScopeDirectory;
}>();
const emit = defineEmits<{ navigate: [path: string, replace: boolean]; "open-navigation": [button: HTMLButtonElement] }>();
const demo = computed(() => props.repository?.mode === "demo");
const collectionElement = ref<AcornCollectionRef | null>(null), reviewPanel = ref<InstanceType<typeof ExplorerReviewPanel> | null>(null);
const rowsElement = ref<HTMLTableSectionElement | null>(null);
const compactReview = ref(window.innerWidth < 980);
const railOpen = ref(true);
const split = ref<AcornSplitLayoutRef | null>(null);
const primarySize = ref<number | null>(null);
const selectedId = computed(() => props.route.recordId);
const headingId = computed(() => selectedId.value && access.value === "ready" ? "explorer-detail-title" : "explorer-title");
const authority = shallowRef<ExplorerAuthority | null>(null);
const access = ref<"loading" | "ready" | "denied" | "error" | "unavailable">("loading");
const showSourceScope = ref(false);
watch([() => props.context, () => props.scopeDirectory, () => props.repository, access],
  async ([context, directory, , state], _, onCleanup) => {
    const request = new AbortController();
    onCleanup(() => request.abort());
    showSourceScope.value = false;
    if (state !== "ready") return;
    const children = await directScopeOptions(directory, context, request.signal).catch(() => []);
    if (!request.signal.aborted) showSourceScope.value = children.length > 0;
  }, { immediate: true });
const accessVersion = ref(0), listVersion = ref(0), detailVersion = ref(0);
const listState = ref<"loading" | "ready" | "error">("loading");
const loadingMessage = "Loading conversations…";
const catalogLoading = computed(() => access.value === "loading" ||
  (access.value === "ready" && !props.route.filterError && listState.value === "loading"));
const detailState = ref<"loading" | "ready" | "unavailable" | "error">("loading");
const detail = shallowRef<ExplorerDetail | null>(null);

const rows = shallowRef<ExplorerRow[]>([]);
const currentPage = ref(1), pageCount = ref(1);
const pendingPage = ref<number | null>(null), failedPage = ref<number | null>(null);
const pagePositions: (ExplorerPosition | null)[] = [null];
const topics = shallowRef<ReadonlyMap<string, ExplorerTopic[]>>(new Map());
const topicsError = ref(false);
const knownOwners = shallowRef<ReadonlyMap<string, string>>(new Map());
const catalog = ref<AcornMainContentRef | null>(null);
let openSource: { element: HTMLElement; offset: number; height: number } | null = null;
let listRequest: AbortController | null = null;
let resizeObserver: ResizeObserver | null = null;

const filtersKey = computed(() => JSON.stringify([
  props.route.filters, props.route.filterError,
  demo.value ? [props.route.query.trim(), props.route.sort, props.route.direction] : null,
]));
const filtered = computed(() => Boolean(props.route.filterError || Object.values(props.route.filters).some(
  value => Array.isArray(value) ? value.length : value && value !== "all",
)));
const ownerIds = computed(() => {
  const { legacyOwner, ownerIds } = props.route.filters;
  if (ownerIds.length) return ownerIds;
  if (!legacyOwner || legacyOwner === "all") return [];
  for (const [id, label] of knownOwners.value) {
    if (id === legacyOwner || label === legacyOwner) return [id];
  }
  return [legacyOwner];
});
const filterFields = computed(() => {
  const owners = new Map(knownOwners.value);
  for (const id of ownerIds.value) if (!owners.has(id)) owners.set(id, demo.value ? id : "Linked owner");
  const ownerOptions = [...owners].map(([id, label]) => ({ id, label })).sort((a, b) => a.label.localeCompare(b.label));
  const topicOptions = (authority.value?.topics ?? []).map(({ id, name, active }) => ({ id, label: active ? name : name + " (archived)" }));
  const linkedTopic = props.route.filters.topicId;
  if (linkedTopic && !topicOptions.some(topic => topic.id === linkedTopic)) topicOptions.push({ id: linkedTopic, label: linkedTopic });
  return [
    ...(ownerOptions.length ? [choiceFilter("owner", "Owner", ownerOptions, { multiple: true, search: "local" })] : []),
    choiceFilter("feedback", "Feedback", [
      { id: "positive", label: "Positive" }, { id: "negative", label: "Negative" }, { id: "none", label: "No feedback" },
    ]),
    ...(topicOptions.length ? [choiceFilter("topic", "Topic", topicOptions, { search: "local" })] : []),
  ];
});
const filterValue = computed(() => {
  const { feedback, topicId } = props.route.filters;
  return {
    join: "and" as const,
    items: [
      ...choicesValue("owner", ownerIds.value).items,
      ...choicesValue("feedback", feedback ? [feedback] : []).items,
      ...choicesValue("topic", topicId ? [topicId] : []).items,
    ],
  };
});
const shownRows = computed(() => {
  if (demo.value) return rows.value;
  const query = props.route.query.trim().toLocaleLowerCase();
  const matches = rows.value.filter(row => row.title.toLocaleLowerCase().includes(query));
  if (!props.route.sort) return matches;
  const field = props.route.sort, sign = props.route.direction === "asc" ? 1 : -1;
  return matches.sort((a, b) => sign * ((a[field] ?? "").localeCompare(b[field] ?? "") || a.id.localeCompare(b.id)));
});
const noPageMatches = computed(() => !demo.value && rows.value.length > 0 && shownRows.value.length === 0);
const result = computed<CollectionResult>(() => {
  if (access.value === "denied" || access.value === "unavailable") return {
    state: "empty", heading: "Explorer unavailable",
    description: access.value === "denied" && !props.scopeLabel ? "Only tenant administrators can review conversations." : "Conversation review is unavailable in this workspace.",
  };
  if (access.value === "error") return {
    state: "error", heading: "Couldn’t verify Explorer access.", action: { id: "retry-access", label: "Retry access check" },
  };
  if (access.value === "ready" && props.route.filterError) return {
    state: "error", heading: "Invalid conversation filters", description: props.route.filterError,
    action: { id: "clear-filters", label: "Clear filters" },
  };
  if (access.value === "ready" && listState.value === "error") return {
    state: "error", heading: "Couldn’t load conversations.", action: { id: "retry-list", label: "Reload conversation list" },
  };
  if (catalogLoading.value) return { state: "ready" };
  if (access.value === "ready" && listState.value === "ready" && !props.route.filterError && !rows.value.length) {
    return filtered.value || props.route.query.trim()
      ? { state: "no-results", heading: "No matching conversations", description: props.route.query.trim() ? "Try a different conversation title." : "Try a different owner, feedback type, or topic." }
      : { state: "empty", heading: "No conversations yet", description: "Conversations appear here when people use your agents." };
  }
  if (noPageMatches.value) return {
    state: "no-results", heading: "No matches on this page", description: "Try a different title or clear the search.",
  };
  return { state: "ready" };
});
const collection = computed<CollectionValue>(() => ({
  title: "Explorer", headingLevel: 1, result: result.value, filtered: filtered.value,
  ...(access.value === "ready" ? {
    search: { query: props.route.query, label: demo.value ? "Search conversations" : "Search titles on this page" },
    filterSet: { fields: filterFields.value, value: filterValue.value, label: "Filter conversations" },
  } : {}),
  ...(access.value === "ready" && listState.value === "ready" && !props.route.filterError ? {
    pagination: {
      page: currentPage.value, busy: pendingPage.value !== null,
      ...(demo.value ? { pageCount: pageCount.value } : { hasNext: currentPage.value < pageCount.value }),
    },
  } : {}),
}));

function rememberOwners(records: ExplorerRow[]) {
  const owners = new Map(knownOwners.value);
  for (const row of records) {
    if (explorerOwnerId(row.ownerId) && (row.owner !== "Unknown owner" || !owners.has(row.ownerId))) {
      owners.set(row.ownerId, row.owner === "Unknown owner" ? "Owner · " + row.ownerId.slice(-8) : row.owner);
    }
  }
  knownOwners.value = owners;
}

function revoke() {
  access.value = "denied";
  authority.value = null;
}

let focusCheck: AbortController | null = null;

watch([() => props.repository, accessVersion], async ([repository], _previous, onCleanup) => {
  focusCheck?.abort();
  focusCheck = null;
  const request = new AbortController();
  onCleanup(() => request.abort());
  authority.value = null;
  knownOwners.value = new Map();
  access.value = repository ? "loading" : "unavailable";
  if (!repository) return;
  try {
    const result = await repository.authorize(request.signal);
    if (request.signal.aborted) return;
    authority.value = result;
    knownOwners.value = result.previewOwners ?? new Map();
    access.value = "ready";
  } catch (error) {
    if (request.signal.aborted) return;
    access.value = error instanceof ExplorerAccessError ? "denied" : "error";
  }
}, { immediate: true });

function rowTarget(id: string) {
  return Array.from(rowsElement.value?.rows ?? []).find(row => row.dataset.acornCollectionRow === id)?.querySelector<HTMLAnchorElement>("a");
}

async function loadList(target: number, retainPage = false) {
  const repository = props.repository;
  if (!repository || access.value !== "ready" || props.route.filterError) return;
  listRequest?.abort();
  const request = listRequest = new AbortController();
  const preview = demo.value ? { query: props.route.query, sort: props.route.sort, direction: props.route.direction } : undefined;
  const filters = props.route.filters;
  const origin = retainPage ? document.activeElement : null;
  pendingPage.value = target;
  failedPage.value = null;
  if (!retainPage) {
    listState.value = "loading";
    rows.value = [];
    currentPage.value = pageCount.value = 1;
    pagePositions.splice(1);
  }
  try {
    const position = preview ? { preview: (target - 1) * labConversationPageSize } : pagePositions[target - 1] ?? null;
    let page = await repository.list(filters, position, request.signal, preview);
    request.signal.throwIfAborted();
    if (preview) {
      const last = Math.max(1, Math.ceil((page.total ?? 0) / labConversationPageSize));
      if (target > last) {
        target = last;
        page = await repository.list(filters, { preview: (target - 1) * labConversationPageSize }, request.signal, preview);
        request.signal.throwIfAborted();
      }
      pageCount.value = last;
    } else {
      if (JSON.stringify(pagePositions[target] ?? null) !== JSON.stringify(page.next)) {
        pagePositions.splice(target);
        if (page.next) pagePositions.push(page.next);
      }
      pageCount.value = pagePositions.length;
    }
    currentPage.value = target;
    rows.value = page.rows;
    rememberOwners(page.rows);
    listState.value = "ready";
    if (preview && target !== props.route.demoPage) {
      emit("navigate", href(selectedId.value, { page: target > 1 ? String(target) : null, limit: null }), true);
    }
    await nextTick();
    if (!request.signal.aborted && origin && (document.activeElement === origin || document.activeElement === document.body)) {
      const first = shownRows.value[0];
      if (first) rowTarget(first.id)?.focus();
      else collectionElement.value?.element?.focusHeading({ preventScroll: true });
    }
  } catch (error) {
    if (request.signal.aborted) return;
    if (error instanceof ExplorerAccessError) revoke();
    else if (retainPage) failedPage.value = target;
    else listState.value = "error";
  } finally {
    if (listRequest === request) pendingPage.value = null;
  }
}

watch([access, filtersKey, listVersion, () => demo.value ? props.route.demoPage : 1], ([status, key, version, page], previous) => {
  if (status === "ready" && !props.route.filterError) {
    const retainPage = previous?.[0] === status && previous[1] === key && previous[2] === version && listState.value === "ready";
    if (!retainPage || page !== currentPage.value) void loadList(page, retainPage);
  } else {
    listRequest?.abort();
    rows.value = [];
    pendingPage.value = failedPage.value = null;
    pageCount.value = currentPage.value = 1;
    pagePositions.splice(1);
  }
}, { immediate: true });

watch([access, selectedId, detailVersion], async ([status, id], _previous, onCleanup) => {
  const request = new AbortController();
  onCleanup(() => request.abort());
  detail.value = null;
  detailState.value = "loading";
  const repository = props.repository;
  if (!repository || !id || status !== "ready") return;
  try {
    const result = await retryRead(signal => repository.detail(id, signal), request.signal);
    if (request.signal.aborted) return;
    detail.value = result;
    rememberOwners([result.row]);
    detailState.value = "ready";
  } catch (error) {
    if (request.signal.aborted) return;
    if (error instanceof ExplorerAccessError) revoke();
    else detailState.value = error instanceof ExplorerUnavailableError ? "unavailable" : "error";
  }
}, { immediate: true });

watch([access, () => rows.value.map(row => row.id).join("\u0000"), () => detail.value?.row.id, listVersion, detailVersion], async ([status, , , lv, dv], previous, onCleanup) => {
  const request = new AbortController();
  onCleanup(() => request.abort());
  const repository = props.repository;
  if (status !== "ready" || !repository?.assignments || authority.value?.topics === null) {
    topics.value = new Map();
    topicsError.value = false;
    return;
  }
  const ids = [...new Set([...rows.value.map(row => row.id), ...(detail.value ? [detail.value.row.id] : [])])];
  if (!ids.length) {
    topics.value = new Map();
    topicsError.value = false;
    return;
  }
  const reloaded = previous !== undefined && (previous[3] !== lv || previous[4] !== dv);
  const existing = previous?.[0] === "ready" && !reloaded ? topics.value : new Map<string, ExplorerTopic[]>();
  const missing = ids.filter(id => !existing.has(id));
  if (!missing.length) {
    topicsError.value = false;
    return;
  }
  topicsError.value = false;
  try {
    const result = await repository.assignments(missing, request.signal);
    if (request.signal.aborted) return;
    const merged = new Map<string, ExplorerTopic[]>();
    for (const id of ids) {
      const value = result.get(id) ?? existing.get(id);
      if (value) merged.set(id, value);
    }
    topics.value = merged;
  } catch (error) {
    if (request.signal.aborted) return;
    if (error instanceof ExplorerAccessError) revoke();
    else topicsError.value = true;
  }
});

async function focusHeading() {
  await nextTick();
  if (selectedId.value && access.value === "ready") reviewPanel.value?.focus();
  else collectionElement.value?.element?.focusHeading({ preventScroll: true });
}
const startupLoading = inject(startupLoadingKey, null);
watch([selectedId, detailState, () => startupLoading?.value], async ([id, , starting], [previousId, , wasStarting], onCleanup) => {
  if (starting) return;
  if (id || wasStarting) void focusHeading();
  else if (previousId) {
    await nextTick();
    const source = openSource;
    openSource = null;
    if (source?.element.isConnected && source.element.getClientRects().length) {
      source.element.focus({ preventScroll: true });
      const list = catalog.value?.element, collection = collectionElement.value?.element;
      if (list && collection && source.offset !== list.scrollTop && source.height === list.clientHeight) {
        const restore = new ResizeObserver(() => {
          if (!source.element.isConnected || source.height !== list.clientHeight) return restore.disconnect();
          list.scrollTop = source.offset;
          if (Math.abs(list.scrollTop - source.offset) < 1) restore.disconnect();
        });
        restore.observe(collection);
        onCleanup(() => restore.disconnect());
      }
    } else collectionElement.value?.element?.focus({ preventScroll: true });
  }
}, { flush: "post" });
watch([access, detail], () => {
  document.title = (detail.value?.row.title ?? "Explorer") + " · AgentFlow";
}, { immediate: true });

function href(id: string | null, changes?: Record<string, string | null>) {
  return explorerPath(props.route, id, changes, demo.value);
}
function rememberOpener(element: HTMLElement) {
  const list = catalog.value?.element;
  openSource = { element, offset: list?.scrollTop ?? 0, height: list?.clientHeight ?? 0 };
}
function navigateLink(event: MouseEvent, path: string, source?: HTMLElement) {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
  event.preventDefault();
  if (source) rememberOpener(source);
  emit("navigate", path, false);
}
function activateRow(event: CustomEvent<CollectionRowActivateRequestDetail>) {
  rememberOpener(event.detail.row);
  emit("navigate", href(event.detail.id), false);
}
function changeFilters(changes: Record<string, string | null>) {
  emit("navigate", href(selectedId.value, { ...changes, page: null, limit: null }), false);
}
function requestFilters(event: CustomEvent<FilterSetChangeDetail>) {
  const { value, validation } = event.detail;
  if (!validation.valid) return;
  const owners = filterChoices(value, "owner");
  const validOwners = owners.filter(id => explorerOwnerId(id));
  const legacyOwner = owners.length === 1 && !validOwners.length ? owners[0] ?? null : null;
  changeFilters({
    owner: legacyOwner,
    userId: validOwners.join(",") || null,
    feedback: filterChoices(value, "feedback")[0] ?? null,
    topicId: filterChoices(value, "topic")[0] ?? null,
  });
}
function resultAction(event: CustomEvent<CollectionActionRequestDetail>) {
  if (event.detail.id === "retry-access") accessVersion.value++;
  if (event.detail.id === "retry-list") listVersion.value++;
  if (event.detail.id === "clear-filters") clearFilters();
}
function clearFilters() {
  changeFilters({ ...Object.fromEntries(explorerFilterKeys.map(key => [key, null])), q: null });
  void nextTick(() => collectionElement.value?.element?.focus({ preventScroll: true }));
}
function changeQuery(event: CustomEvent<CollectionQueryRequestDetail>) {
  emit("navigate", href(selectedId.value, {
    q: event.detail.query || null,
    ...(demo.value ? { page: null, limit: null } : {}),
  }), true);
}
function changePage(target: number) {
  if (pendingPage.value !== null || target === currentPage.value || target < 1 || target > pageCount.value) return;
  if (demo.value) emit("navigate", href(selectedId.value, { page: target > 1 ? String(target) : null, limit: null }), false);
  else void loadList(target, true);
}
function sort(field: ExplorerSort) {
  const direction = props.route.sort === field && props.route.direction === "asc" ? "desc" : "asc";
  emit("navigate", href(selectedId.value, { sort: field, direction, ...(demo.value ? { page: null, limit: null } : {}) }), false);
}
function ariaSort(field: ExplorerSort) {
  return props.route.sort === field ? (props.route.direction === "asc" ? "ascending" : "descending") : "none";
}
function agentName(row: ExplorerRow) {
  return row.agent !== "Unknown agent" ? row.agent : authority.value?.agentNames.get(row.agentId ?? "") ?? row.agent;
}
function ownerName(row: ExplorerRow) {
  return row.owner !== "Unknown owner" ? row.owner : knownOwners.value.get(row.ownerId ?? "") ?? row.owner;
}
function resize(event: CustomEvent<SplitResizeDetail>) {
  if (event.detail.phase !== "update") return;
  (event.currentTarget as SplitLayoutElement).primarySize = event.detail.primarySize;
  primarySize.value = event.detail.primarySize;
}
async function checkAccess() {
  if (demo.value || document.visibilityState !== "visible") return;
  const repository = props.repository;
  if (!repository) return;
  if (access.value !== "ready") {
    accessVersion.value++;
    return;
  }
  focusCheck?.abort();
  const controller = focusCheck = new AbortController();
  try {
    const result = await repository.authorize(controller.signal);
    if (controller.signal.aborted || repository !== props.repository) return;
    authority.value = result;
  } catch (error) {
    if (controller.signal.aborted || repository !== props.repository) return;
    if (error instanceof ExplorerAccessError) revoke();
    else {
      listRequest?.abort();
      rows.value = [];
      detail.value = null;
      topics.value = new Map();
      authority.value = null;
      access.value = "error";
    }
  } finally {
    if (focusCheck === controller) focusCheck = null;
  }
}
onMounted(() => {
  window.addEventListener("focus", checkAccess);
  resizeObserver = new ResizeObserver(entries => {
    for (const entry of entries) {
      const width = entry.contentRect.width;
      if (!width) continue;
      compactReview.value = width < 980;
    }
  });
  if (split.value?.element) resizeObserver.observe(split.value.element);
  void focusHeading();
});
onBeforeUnmount(() => { focusCheck?.abort(); window.removeEventListener("focus", checkAccess); resizeObserver?.disconnect(); listRequest?.abort(); });
defineExpose({ focusHeading, headingId });
holdStartupWhile(() => access.value === "loading" || (access.value === "ready" && (listState.value === "loading" || Boolean(selectedId.value && detailState.value === "loading"))));
</script>

<template>
  <AcornSplitLayout ref="split" class="lab-split" :view="selectedId && access === 'ready' ? (compactReview ? 'companion' : 'split') : 'primary'" :bounds="{ primaryMin: 540, companionMin: 440 }"
    :primary-size="primarySize" primary-label="Explorer" companion-label="Conversation review" @split-resize="resize" @split-dismiss-request="$emit('navigate', href(null), false)">
    <template #primary>
      <main class="lab-main" aria-label="Explorer">
        <AgentLabLayout active-page="explorer" main-content-scroll="none" :menu-open="menuOpen" :link="path => retainScope(path, route.search)"
          @navigate="navigateLink" @open-navigation="$emit('open-navigation', $event)">
            <AcornMainContent ref="catalog" class="explorer-catalog" variant="constrained" :data-composition-type="routedViews.explorer.type">
              <AcornCollection id="explorer-title" ref="collectionElement" :value="collection"
                @collection-query-request="changeQuery" @collection-clear-request="clearFilters"
                @collection-filter-change-request="requestFilters" @collection-action-request="resultAction"
                @pagination-page-request="changePage($event.detail.page)" @collection-row-activate-request="activateRow">
                <template #filters>
                  <AcornText v-if="access === 'ready'" size="sm" tone="secondary">
                    <p>{{ scopeLabel ? `Conversations in ${scopeLabel}` : "All tenant conversations" }}</p>
                  </AcornText>
                  <AcornText v-if="access === 'ready' && authority?.topics === null" size="sm" tone="secondary"><p>Topic choices are unavailable.</p></AcornText>
                  <AcornText v-if="access === 'ready' && (route.filters.createdFrom || route.filters.createdBefore)" size="sm" tone="secondary">
                    <p v-if="route.filters.createdFrom && route.filters.createdBefore">Created {{ route.filters.createdFrom }} up to {{ route.filters.createdBefore }} (exclusive, UTC)</p>
                    <p v-else-if="route.filters.createdFrom">Created on or after {{ route.filters.createdFrom }} (UTC)</p>
                    <p v-else>Created before {{ route.filters.createdBefore }} (UTC)</p>
                  </AcornText>
                </template>
                <AcornTable identity-size="compact" :hidden="!catalogLoading && result.state !== 'ready'">
                  <table v-responsive-columns="tableColumns.conversations" aria-label="Conversations" :aria-busy="catalogLoading" class="explorer-table">
                    <thead><tr>
                      <th scope="col" :aria-sort="ariaSort('title')"><button type="button" data-acorn-table-header-action :disabled="catalogLoading" @click="sort('title')">Conversation<AppIcon :name="route.sort === 'title' ? route.direction === 'asc' ? 'action.sort-asc' : 'action.sort-desc' : 'action.sort'" /></button></th>
                      <th v-if="showSourceScope" scope="col">Source scope</th>
                      <th scope="col">Owner</th><th scope="col">Agent</th><th scope="col">Feedback</th>
                      <th scope="col" :aria-sort="ariaSort('updated')"><button type="button" data-acorn-table-header-action :disabled="catalogLoading" @click="sort('updated')">Updated<AppIcon :name="route.sort === 'updated' ? route.direction === 'asc' ? 'action.sort-asc' : 'action.sort-desc' : 'action.sort'" /></button></th>
                      <th v-if="authority?.topics !== null" scope="col">Topics</th>
                    </tr></thead>
                    <tbody ref="rowsElement">
                      <tr v-if="catalogLoading">
                        <td :colspan="(authority?.topics === null ? 5 : 6) + Number(showSourceScope)">
                          <CollectionLoadingState :message="loadingMessage" />
                        </td>
                      </tr>
                      <tr v-for="row in shownRows" :key="row.id" :data-acorn-collection-row="row.id" :aria-selected="selectedId === row.id ? 'true' : undefined">
                        <th scope="row">
                          <TableRecordIdentity :name="row.title" icon="action.chat" :href="href(row.id)"
                            data-acorn-table-row-highlight :aria-current="selectedId === row.id ? 'true' : undefined"
                            @activate="navigateLink($event, href(row.id), $event.currentTarget as HTMLElement)" />
                        </th>
                        <td v-if="showSourceScope">{{ explorerSourceScope(row.scope) }}</td>
                        <td>{{ ownerName(row) }}</td><td>{{ agentName(row) }}</td>
                        <td>{{ row.feedback.length === 2 ? 'Positive and negative' : row.feedback[0] === 'positive' ? 'Positive' : row.feedback[0] === 'negative' ? 'Negative' : 'No feedback' }}</td>
                        <td><time v-if="row.updated" :datetime="row.updated">{{ labDateLabel(row.updated) }}</time><template v-else>—</template></td>
                        <td v-if="authority?.topics !== null"><AcornStack v-if="topics.get(row.id)?.length" direction="inline"><AcornBadge v-for="topic in topics.get(row.id)" :key="topic.id" size="sm">{{ topic.name }}</AcornBadge></AcornStack><template v-else>—</template></td>
                      </tr>
                    </tbody>
                  </table>
                </AcornTable>
              </AcornCollection>
              <AcornText size="sm" role="status"><p class="sr-only">{{ catalogLoading ? loadingMessage : '' }}</p></AcornText>
              <template v-if="access === 'ready' && listState === 'ready' && !route.filterError">
                <ReadFailureAlert v-if="failedPage !== null" message="Couldn’t load that page of conversations." @retry="loadList(failedPage!, true)" />
                <AcornText v-if="topicsError" size="sm" tone="secondary" role="status"><p>Conversation topic labels are unavailable.</p></AcornText>
                <AcornText v-if="!demo && route.sort && pageCount > 1" size="sm" tone="secondary"><p>Sorted within this page</p></AcornText>
              </template>
            </AcornMainContent>
        </AgentLabLayout>
      </main>
    </template>
    <template #companion>
      <ExplorerReviewPanel v-if="selectedId && repository && access === 'ready'" :id="selectedId" :key="selectedId" v-model:rail-open="railOpen"
        ref="reviewPanel" :state="detailState" :detail="detail" :repository="repository" :route="route" :topics="topics.get(selectedId) ?? []"
        :agent-name="detail ? agentName(detail.row) : null" :owner-name="detail ? ownerName(detail.row) : null"
        @navigate="navigateLink" @retry="detailVersion++" @close="$emit('navigate', href(null), false)" />
    </template>
  </AcornSplitLayout>
</template>

<style scoped>
.explorer-catalog { block-size: 100%; overflow: auto; overflow-anchor: none; }
.explorer-table { inline-size: 100%; min-inline-size: 38rem; }
.explorer-table th:first-child { inline-size: 35%; }
.explorer-table td:not(:first-child) { white-space: nowrap; }
</style>

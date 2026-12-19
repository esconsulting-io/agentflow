<script setup lang="ts">
import CollectionLoadingState from "../tables/CollectionLoadingState.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import { computed, onBeforeUnmount, ref, shallowRef, watch } from "vue";
import { AcornBadge, AcornButton, AcornCollection, AcornDataTable, AcornEmptyState, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import type { AcornDataTableInstance, CollectionAction, CollectionActionRenderer, CollectionQueryRequestDetail, CollectionValue, DataTableColumn, DataTableSort, DataTableValue, FilterSetChangeDetail } from "@esconsulting-io/acorn-ui-vue";
import { AcornText } from "../AcornTypography";
import AppIcon from "../AppIcon.vue";
import TableRecordIdentity from "../tables/TableRecordIdentity.vue";
import { loadDemoResourceCatalog, resourceCatalogColumns, resourceCatalogs } from "../../lib/resource-catalog";
import type { CatalogColumn, ResourceCatalogRow, ResourceCatalogSection } from "../../lib/resource-catalog";
import { availabilityFilter, choiceFilter, emptyFilters, filterChoices, matchesAvailability } from "../../lib/collection-filters";

const props = defineProps<{
  section: ResourceCatalogSection;
  dataKey?: string;
  loadRecords?: (signal: AbortSignal) => Promise<ResourceCatalogRow[]>;
  cachedRecords?: () => ResourceCatalogRow[] | null;
  consumeInitialRecords?: () => ResourceCatalogRow[] | null;
  deferInitialLoad?: boolean;
  columns?: readonly CatalogColumn[];
  searchValues?: (row: ResourceCatalogRow) => readonly string[];
  primaryAction?: CollectionAction;
  renderAction?: CollectionActionRenderer;
  activatable?: boolean;
  detailsAvailable?: boolean;
  selectedId?: string;
  searchQuery?: string;
}>();
defineSlots<{ availability?(props: { record: ResourceCatalogRow }): unknown; scope?(props: { record: ResourceCatalogRow }): unknown }>();
const emit = defineEmits<{ 'select-record': [record: ResourceCatalogRow, source: HTMLElement]; 'update:searchQuery': [value: string] }>();
const definition = computed(() => resourceCatalogs[props.section]);
const columns = computed(() => props.columns ?? resourceCatalogColumns[props.section]);
const CatalogDataTable = AcornDataTable as new () => AcornDataTableInstance<ResourceCatalogRow>;
const tableElement = ref<AcornDataTableInstance<ResourceCatalogRow> | null>(null);
const records = shallowRef<ResourceCatalogRow[]>([]);
const state = ref<"loading" | "ready" | "error">("loading");
const query = ref(props.searchQuery ?? "");
const filters = ref(emptyFilters);
const fields = computed(() => [
  ...(columns.value.some(column => column.field === 'source') ? [choiceFilter('source', 'Source', [{ id: 'System', label: 'System' }, { id: 'User', label: 'User' }], { multiple: true })] : []),
  ...(columns.value.some(column => column.field === 'available') ? [availabilityFilter] : []),
]);
const hasFilters = computed(() => Boolean(query.value.trim() || filters.value.items.length));
const sortField = ref<keyof ResourceCatalogRow>("name");
const direction = ref<"asc" | "desc" | null>("asc");
const rows = computed(() => {
  const normalized = query.value.trim().toLocaleLowerCase();
  const sources = filterChoices(filters.value, 'source'), availability = filterChoices(filters.value, 'availability');
  return records.value.filter(row => (!sources.length || sources.includes(row.source)) && matchesAvailability(row.available, availability) && (props.searchValues
    ? props.searchValues(row).some(value => value.toLocaleLowerCase().includes(normalized))
    : `${row.name} ${row.description} ${row.group ?? ""} ${row.tags?.join(" ") ?? ""} ${row.source}`.toLocaleLowerCase().includes(normalized)))
    .sort((a, b) => {
      if (direction.value === null) return a.name.localeCompare(b.name) || a.id.localeCompare(b.id);
      const left = a[sortField.value] ?? "", right = b[sortField.value] ?? "";
      const order = typeof left === "number" && typeof right === "number" ? left - right
        : typeof left === "boolean" && typeof right === "boolean" ? Number(left) - Number(right)
        : sortField.value === "updatedAt" ? (Date.parse(String(left)) || 0) - (Date.parse(String(right)) || 0)
        : String(left).localeCompare(String(right));
      return (direction.value === "asc" ? 1 : -1) * (order || a.name.localeCompare(b.name) || a.id.localeCompare(b.id));
    });
});
const collectionValue = computed<CollectionValue>(() => ({
  title: definition.value.label,
  filtered: Boolean(filters.value.items.length),
  headingLevel: 2,
  rowActivation: Boolean(props.activatable && state.value === 'ready'),
  search: { query: query.value, label: `Search ${definition.value.label.toLocaleLowerCase()}`, size: 'md' },
  ...(fields.value.length ? { filterSet: {
    fields: fields.value,
    value: filters.value,
    label: `Filter ${definition.value.label.toLocaleLowerCase()}`,
    disabled: state.value !== 'ready',
  } } : {}),
  ...(props.primaryAction ? { primaryAction: {
    ...props.primaryAction,
    disabled: Boolean(props.primaryAction.disabled || props.primaryAction.pending || state.value !== 'ready'),
    disabledReason: state.value === 'loading' ? `Wait for ${definition.value.label.toLocaleLowerCase()} to finish loading.`
      : state.value === 'error' ? `Load ${definition.value.label.toLocaleLowerCase()} before creating an item.`
      : props.primaryAction.disabledReason,
  } } : {}),
}));
const tableColumns = computed<DataTableColumn<ResourceCatalogRow>[]>(() => columns.value.map(column => ({
  id: column.field,
  label: column.label,
  value: row => row[column.field],
  identity: column.field === 'name',
  sortable: column.sortable,
  alignment: column.kind === 'number' ? 'end' : 'start',
  responsivePriority: !props.detailsAvailable || column.field === 'name' || column.field === 'available' ? 'primary'
    : column.field === 'description' || column.field === 'tags' ? 'tertiary' : 'secondary',
  minWidth: column.field === 'name' ? '12rem' : column.field === 'description' ? '16rem'
    : column.field === 'available' ? '6rem' : column.field === 'scopeLabel' ? '11rem'
    : column.kind === 'tags' ? '8rem' : '6rem',
  ...(column.field !== 'name' && column.field !== 'description' ? { width: '1%' } : {}),
})));
const tableValue = computed<DataTableValue<ResourceCatalogRow>>(() => ({
  label: definition.value.label,
  rows: rows.value,
  rowKey: row => row.id,
  columns: tableColumns.value,
  sort: direction.value ? { columnId: sortField.value, direction: direction.value } : null,
  result: state.value === 'loading' ? { status: 'loading', message: `Loading ${definition.value.label.toLocaleLowerCase()}…` }
    : state.value === 'error' ? { status: 'error', message: `Couldn’t load ${definition.value.label.toLocaleLowerCase()}.` } : { status: 'ready' },
  emptyMessage: hasFilters.value ? `No matching ${definition.value.label.toLocaleLowerCase()}` : definition.value.empty,
  rowActivation: props.activatable ? 'request' : false,
  selectedRowKey: props.selectedId ?? null,
  responsive: 'priority',
  priorityOverflow: 'scroll',
  rowDividers: 'header-only',
  identitySize: 'compact', captionVisibility: 'visually-hidden',
}));
let request: AbortController | null = null;
function adoptRecords(result: ResourceCatalogRow[]) {
  request?.abort();
  request = null;
  records.value = result;
  state.value = "ready";
}
function failLoad() {
  request?.abort();
  request = null;
  records.value = [];
  state.value = "error";
}
async function load(force = false) {
  request?.abort();
  request = null;
  let usedCache = false;
  if (!force) {
    const initial = props.consumeInitialRecords?.() ?? null;
    if (initial !== null) {
      records.value = initial;
      state.value = "ready";
      return;
    }
    const cached = props.cachedRecords?.() ?? null;
    if (cached !== null) {
      records.value = cached;
      state.value = "ready";
      usedCache = true;
    }
    if (props.deferInitialLoad) {
      if (!usedCache) {
        state.value = "loading";
        records.value = [];
      }
      return;
    }
  }
  const current = request = new AbortController();
  if (!usedCache) {
    state.value = "loading";
    records.value = [];
  }
  try {
    const result = await (props.loadRecords ? props.loadRecords(current.signal) : loadDemoResourceCatalog(props.section, current.signal));
    if (current !== request || current.signal.aborted) return;
    records.value = result;
    state.value = "ready";
  } catch {
    if (current !== request || current.signal.aborted) return;
    records.value = [];
    state.value = "error";
  } finally {
    if (current === request) request = null;
  }
}
function sort(event: CustomEvent<DataTableSort | null>) {
  if (state.value !== 'ready') return;
  const column = columns.value.find(column => column.field === event.detail?.columnId && column.sortable);
  if (event.detail && !column) return;
  direction.value = event.detail?.direction ?? null;
  if (column) sortField.value = column.field;
}
function setSearchQuery(value: string) { query.value = value; emit('update:searchQuery', value); }
function updateQuery(event: CustomEvent<CollectionQueryRequestDetail>) { setSearchQuery(event.detail.query); }
function clearFilters() { filters.value = emptyFilters; setSearchQuery(''); }
function changeFilters(event: CustomEvent<FilterSetChangeDetail>) {
  if (event.detail.validation.valid) filters.value = event.detail.value;
}
function selectRecord(record: ResourceCatalogRow, source: HTMLElement) {
  if (props.activatable && state.value === 'ready') emit('select-record', record, source);
}
function retry() {
  tableElement.value?.element?.querySelector<HTMLTableElement>('table')?.focus({ preventScroll: true });
  void load(true);
}
const dateFormat = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
function formatDate(value?: string) { return value ? dateFormat.format(new Date(value)) : "—"; }
let initialized = false;
watch(() => props.section, () => { query.value = props.searchQuery ?? "";filters.value = emptyFilters;sortField.value = "name";direction.value = "asc";initialized = true;void load(); }, { immediate: true });
watch(() => props.searchQuery, value => { if (value !== undefined) query.value = value; });
watch(() => props.dataKey, () => { filters.value = emptyFilters; });
watch([() => props.dataKey, () => props.loadRecords], () => { if (initialized) void load(false); });
watch(() => props.deferInitialLoad, (deferred, wasDeferred) => { if (wasDeferred && !deferred && state.value === "loading" && !request) void load(false); });
defineExpose({ adoptRecords, failLoad });
onBeforeUnmount(() => { request?.abort();request = null; });
holdStartupWhile(() => state.value === "loading");
</script>

<template>
  <AcornStack>
    <AcornCollection :value="collectionValue" :render-action="renderAction" @collection-query-request="updateQuery" @collection-filter-change-request="changeFilters" @collection-clear-request="clearFilters">
      <CatalogDataTable ref="tableElement" :value="tableValue" @data-table-sort-request="sort" @data-table-retry-request="retry">
        <template #header="{ column, sort: activeSort, requestSort }">
          <button v-if="column.sortable" type="button" data-acorn-table-header-action :disabled="state !== 'ready'" @click="requestSort(activeSort?.columnId !== column.id ? 'asc' : activeSort.direction === 'asc' ? 'desc' : null)">{{ column.label }}<AppIcon :name="activeSort?.columnId === column.id ? activeSort.direction === 'asc' ? 'action.sort-asc' : 'action.sort-desc' : 'action.sort'" /></button>
          <span v-else>{{ column.label }}</span>
        </template>
        <template #cell="{ row, column, columnId, value }">
          <TableRecordIdentity v-if="column.identity" :name="row.name" :description="row.description" :icon="definition.icon" :action-label="activatable ? `Open ${row.name}` : undefined" :data-resource-catalog-open="activatable ? '' : undefined" @activate="selectRecord(row, $event.currentTarget as HTMLElement)" />
          <span v-else-if="columnId === 'description'" class="resource-catalog-description" :class="{ 'resource-catalog-description-clamped': detailsAvailable }" data-acorn-table-description>{{ row.description || '—' }}</span>
          <div v-else-if="columnId === 'tags' && row.tags?.length" class="resource-catalog-tags"><AcornBadge v-for="tag in row.tags" :key="tag" size="sm">{{ tag }}</AcornBadge></div>
          <slot v-else-if="columnId === 'available'" name="availability" :record="row"><AcornBadge :tone="row.available ? 'success' : 'neutral'" size="sm">{{ row.available ? 'Available' : 'Unavailable' }}</AcornBadge></slot>
          <slot v-else-if="columnId === 'scopeLabel'" name="scope" :record="row">{{ row.scopeLabel || '—' }}</slot>
          <time v-else-if="columnId === 'updatedAt' && row.updatedAt" :datetime="row.updatedAt">{{ formatDate(row.updatedAt) }}</time>
          <span v-else :data-acorn-table-numeric="column.alignment === 'end' ? '' : undefined">{{ value === '' || value === undefined || Array.isArray(value) && !value.length ? '—' : value }}</span>
        </template>
        <template #state="{ kind, message, requestRetry }">
          <div class="resource-catalog-feedback">
            <CollectionLoadingState v-if="kind === 'loading'" :message="message" />
            <template v-else-if="kind === 'error'"><AcornText size="sm" role="alert"><p>{{ message }}</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="requestRetry">Retry loading</button></AcornButton></template>
            <AcornEmptyState v-else :value="{
              heading: message,
              headingLevel: 3,
              description: hasFilters ? (filters.items.length ? 'Try a different search or change the filters.' : 'Try a different search or clear it.') : undefined,
            }" />
          </div>
        </template>
      </CatalogDataTable>
    </AcornCollection>
  </AcornStack>
</template>

<style scoped>
.resource-catalog-description { display: block; max-inline-size: 28rem; white-space: normal; }
.resource-catalog-description-clamped { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }
.resource-catalog-tags { display: flex; flex-wrap: wrap; gap: var(--acorn-space-xs); }
.resource-catalog-feedback { display: flex; flex-direction: column; gap: var(--acorn-space-md); }
</style>

<script setup lang="ts">
import { computed, ref } from 'vue';
import { AcornCollection, AcornDataTable, AcornSwitch } from '@esconsulting-io/acorn-ui-vue';
import type {
  AcornDataTableInstance, CollectionActionRequestDetail, CollectionValue,
  DataTableColumn, DataTableSort, DataTableValue, FilterSetChangeDetail,
} from '@esconsulting-io/acorn-ui-vue';
import AppIcon from '../../src/components/AppIcon.vue';
import TableRecordIdentity from '../../src/components/tables/TableRecordIdentity.vue';
import { artifactDisplayMode, artifactLabel, artifactSource, type ArtifactTypeRecord } from '../../src/lib/artifacts';
import { availabilityFilter, choiceFilter, emptyFilters, filterChoices, matchesAvailability } from '../../src/lib/collection-filters';

const props = defineProps<{
  records: ArtifactTypeRecord[];
  group: 'all' | 'inline' | 'panel';
  grouped: boolean;
  selected?: string;
}>();
const emit = defineEmits<{
  select: [type: ArtifactTypeRecord, source: HTMLElement];
  availability: [type: ArtifactTypeRecord, input: HTMLInputElement];
}>();
const query = ref('');
const filters = ref(emptyFilters);
const sort = ref<DataTableSort>({ columnId: 'name', direction: 'asc' });
const fields = computed(() => [
  ...(!props.grouped ? [choiceFilter('display', 'Display mode', [
    { id: 'Inline', label: 'Inline' }, { id: 'Panel', label: 'Panel' },
  ], { multiple: true })] : []),
  choiceFilter('source', 'Source', [{ id: 'System', label: 'System' }, { id: 'User', label: 'User' }], { multiple: true }),
  availabilityFilter,
]);
const columns: DataTableColumn<ArtifactTypeRecord>[] = [
  { id: 'name', label: 'Name', value: artifactLabel, identity: true, sortable: true, minWidth: '9rem', responsivePriority: 'primary' },
  { id: 'description', label: 'Description', value: (row) => row.description ?? '—', minWidth: '13rem', responsivePriority: 'tertiary' },
  { id: 'display', label: 'Display mode', value: artifactDisplayMode, sortable: true, minWidth: '7rem', width: '1%', responsivePriority: 'secondary' },
  { id: 'source', label: 'Source', value: artifactSource, sortable: true, minWidth: '5rem', width: '1%', responsivePriority: 'secondary' },
  { id: 'availability', label: 'Available', value: (row) => row.available, sortable: true, minWidth: '6.25rem', width: '1%', responsivePriority: 'primary' },
];

const rows = computed(() => {
  const needle = query.value.trim().toLocaleLowerCase();
  const sources = filterChoices(filters.value, 'source');
  const displays = filterChoices(filters.value, 'display');
  const availability = filterChoices(filters.value, 'availability');
  const column = columns.find((column) => column.id === sort.value.columnId) ?? columns[0];
  return props.records.filter((row) =>
    (props.group === 'all' || row.display_mode === props.group) &&
    (!sources.length || sources.includes(artifactSource(row))) &&
    (!displays.length || displays.includes(artifactDisplayMode(row))) &&
    matchesAvailability(row.available, availability) &&
    [artifactLabel(row), row.description, row.name, artifactDisplayMode(row), artifactSource(row)]
      .some((value) => value?.toLocaleLowerCase().includes(needle)))
    .sort((a, b) => {
      const order = String(column.value(a)).localeCompare(String(column.value(b))) || artifactLabel(a).localeCompare(artifactLabel(b));
      return sort.value.direction === 'desc' ? -order : order;
    });
});
const collection = computed<CollectionValue>(() => ({
  title: 'Artifacts',
  header: 'hidden',
  headingLevel: 2,
  filtered: Boolean(query.value.trim() || filters.value.items.length),
  rowActivation: true,
  search: { query: query.value, label: 'Search artifact types', size: 'md' },
  filterSet: { fields: fields.value, value: filters.value, label: 'Filter artifact types' },
  result: rows.value.length ? { state: 'ready' } : {
    state: 'no-results', heading: 'No matching artifact types', description: 'Adjust your search or clear your filters.',
    action: { id: 'clear', label: 'Clear search and filters' },
  },
}));
const ArtifactDataTable = AcornDataTable as new () => AcornDataTableInstance<ArtifactTypeRecord>;
const table = computed<DataTableValue<ArtifactTypeRecord>>(() => ({
  label: 'Artifact types',
  rows: rows.value,
  rowKey: (row) => row.id,
  columns: props.group === 'all' ? columns : columns.filter((column) => column.id !== 'display'),
  sort: sort.value,
  responsive: 'priority',
  priorityOverflow: 'scroll',
  identitySize: 'compact',
  captionVisibility: 'visually-hidden',
  rowDividers: 'header-only',
  rowActivation: true,
  selectedRowKey: props.selected ?? null,
  result: { status: 'ready' },
}));

function applyFilters(event: CustomEvent<FilterSetChangeDetail>) {
  if (event.detail.validation.valid) filters.value = event.detail.value;
}
function clear() {
  filters.value = emptyFilters;
  query.value = '';
}
function requestSort(event: CustomEvent<DataTableSort | null>) {
  if (event.detail) sort.value = event.detail;
}
function requestAvailability(row: ArtifactTypeRecord, event: Event) {
  const input = event.target as HTMLInputElement;
  input.checked = row.available;
  emit('availability', row, input);
}
function collectionAction(event: CustomEvent<CollectionActionRequestDetail>) {
  if (event.detail.id === 'clear') clear();
}
</script>

<template>
  <AcornCollection :value="collection" aria-label="Registered artifact types"
    @collection-query-request="query = $event.detail.query" @collection-filter-change-request="applyFilters"
    @collection-clear-request="clear" @collection-action-request="collectionAction">
    <ArtifactDataTable :value="table" @data-table-sort-request="requestSort">
      <template #header="{ column, sort: activeSort, requestSort: sortColumn }">
        <button v-if="column.sortable" type="button" data-acorn-table-header-action
          @click="sortColumn(activeSort?.columnId === column.id && activeSort.direction === 'asc' ? 'desc' : 'asc')">
          {{ column.label }}
          <AppIcon :name="activeSort?.columnId === column.id ? (activeSort.direction === 'asc' ? 'action.sort-asc' : 'action.sort-desc') : 'action.sort'" />
        </button>
        <span v-else>{{ column.label }}</span>
      </template>
      <template #cell="{ row, columnId, value }">
        <TableRecordIdentity v-if="columnId === 'name'" :name="artifactLabel(row)" :description="row.description ?? ''" icon="page.artifacts"
          :action-label="`View ${artifactLabel(row)} details`" @activate="emit('select', row, $event.currentTarget as HTMLElement)" />
        <span v-else-if="columnId === 'description'" class="artifact-description" data-acorn-table-description>{{ value }}</span>
        <AcornSwitch v-else-if="columnId === 'availability'" size="sm" @click.stop>
          <input type="checkbox" role="switch" :aria-label="`${artifactLabel(row)} availability`"
            :checked="row.available" @change="requestAvailability(row, $event)">
        </AcornSwitch>
        <span v-else>{{ value }}</span>
      </template>
    </ArtifactDataTable>
  </AcornCollection>
</template>

<style scoped>
.artifact-description {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  line-clamp: 2;
  overflow: hidden;
  overflow-wrap: anywhere;
}
</style>

<script setup lang="ts">
import ResourceAvailability from "../tables/ResourceAvailability.vue";
import CollectionLoadingState from "../tables/CollectionLoadingState.vue";
import ReadFailureAlert from "../ReadFailureAlert.vue";
import { computed, ref, watch } from 'vue';
import { AcornBadge, AcornButton, AcornCollection, AcornConfirmationDialog, AcornDataTable, AcornEmptyState } from '@es-agentflow/acorn-ui-vue';
import type { AcornCollectionRef, AcornDataTableInstance, CollectionActionRequestDetail, CollectionQueryRequestDetail, CollectionValue, ConfirmationDialogActionDetail, DataTableColumn, DataTableHeaderContext, DataTableSort, DataTableValue, FilterSetChangeDetail, PaginationPageRequestDetail } from '@es-agentflow/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import TableRowActions from '../tables/TableRowActions.vue';
import type { TableRowAction } from '../tables/TableRowActions.vue';
import type { KnowledgeBaseSort, KnowledgeBaseSortField, KnowledgeBaseSummary } from '../../lib/knowledge-bases';
import { rowOperationBusy } from '../../lib/knowledge-base-row-operations';
import type { KnowledgeBaseRowOperation } from '../../lib/knowledge-base-row-operations';
import { knowledgeBaseColumns, knowledgeBaseStatus, sortKnowledgeBases } from '../../lib/knowledge-bases';
import { choiceFilter, choicesValue, filterChoices } from '../../lib/collection-filters';

const props = defineProps<{ availabilityBusy?:boolean;availabilityBlocked?:(id:string)=>boolean;records: KnowledgeBaseSummary[]; state: 'loading' | 'ready' | 'error' | 'access-denied'; query: string; groups: readonly string[]; sort: KnowledgeBaseSort; operations:Record<string,KnowledgeBaseRowOperation>;canRefresh:boolean;canDelete:boolean;canRecover?:boolean;blockedKbIds?:ReadonlySet<string> }>();
const emit = defineEmits<{ availability:[row:KnowledgeBaseSummary,value:boolean|null];query: [query: string]; groups: [groups: readonly string[]]; sort: [sort: KnowledgeBaseSort]; retry: []; select:[row:KnowledgeBaseSummary,source:HTMLButtonElement];create:[source:HTMLButtonElement];activity:[source:HTMLButtonElement];refresh:[row:KnowledgeBaseSummary];delete:[row:KnowledgeBaseSummary] }>();
const KnowledgeBaseDataTable = AcornDataTable as new () => AcornDataTableInstance<KnowledgeBaseSummary>;
const collection = ref<AcornCollectionRef | null>(null);
const tableElement = ref<AcornDataTableInstance<KnowledgeBaseSummary> | null>(null);
const pageSize = 20, page = ref(1);
const pendingDeletion=ref<KnowledgeBaseSummary|null>(null),deleteOpen=ref(false),deleteReturn=ref<HTMLElement|null>(null),deleteFinalFocus=ref<HTMLElement|null>(null);
function focusTable() { tableElement.value?.element?.querySelector<HTMLTableElement>('table')?.focus({ preventScroll: true }); }
function retry() { focusTable();emit('retry'); }
function requestDelete(row:KnowledgeBaseSummary,source:HTMLElement){pendingDeletion.value=row;deleteReturn.value=source;deleteFinalFocus.value=source;deleteOpen.value=true;}
function unavailableReason(row: KnowledgeBaseSummary, action: 'refresh' | 'delete'): string | null {
  if (props.state !== 'ready') return 'Wait for the collection to finish loading.';
  if(props.blockedKbIds?.has(row.id))return 'Another file operation needs completion or review.';
  const operation = props.operations[row.id];
  if (rowOperationBusy(operation)) {
    if (operation?.phase === 'uncertain') return 'Check the previous action’s status before trying again.';
    if (operation?.readbackError) return 'Confirm the previous action’s result before trying again.';
    return operation?.kind === 'delete' ? 'Deletion is in progress.' : 'Refresh is in progress.';
  }
  if (action === 'refresh' && !props.canRefresh) return 'Refresh is unavailable in this workspace.';
  if (action === 'delete' && !props.canDelete) return 'Deletion is unavailable in this workspace.';
  return null;
}
function rowActions(row: KnowledgeBaseSummary): TableRowAction[] {
  const refresh = unavailableReason(row, 'refresh');
  const remove = unavailableReason(row, 'delete');
  return [
    { id: 'refresh', label: 'Reindex', icon: 'action.reindex', disabled: Boolean(refresh), reason: refresh },
    { id: 'delete', label: 'Delete', icon: 'action.remove', destructive: true, disabled: Boolean(remove), reason: remove },
  ];
}
function selectAction(row: KnowledgeBaseSummary, action: string, source: HTMLButtonElement) {
  if ((action !== 'refresh' && action !== 'delete') || unavailableReason(row, action)) return;
  if (action === 'refresh') emit('refresh', row);
  else requestDelete(row, source);
}
function decideDelete(event:CustomEvent<ConfirmationDialogActionDetail>){
 const row=pendingDeletion.value;
 if(event.detail.action==='confirm'&&row){deleteFinalFocus.value=tableElement.value?.element?.querySelector('table')??null;emit('delete',row);}
 else deleteFinalFocus.value=deleteReturn.value;
 deleteOpen.value=false;
}
const availableGroups = computed(() => [...new Set([...props.records.map(row => row.group).filter(group => group.trim()), ...props.groups])].sort());
const filterValue = computed(() => choicesValue('group', props.groups));
const filterFields = computed(() => availableGroups.value.length
  ? [choiceFilter('group', 'Group', availableGroups.value.map(id => ({ id, label: id })), { multiple: true })]
  : []);
function updateGroup(event: CustomEvent<FilterSetChangeDetail>) {
  if (props.state !== 'ready' || !event.detail.validation.valid) return;
  emit('groups', filterChoices(event.detail.value, 'group'));
}
const rows = computed(() => sortKnowledgeBases(props.records.filter(row => (!props.groups.length || props.groups.includes(row.group)) && `${row.name} ${row.description} ${row.group}`.toLocaleLowerCase().includes(props.query.trim().toLocaleLowerCase())), props.sort));
const pageCount = computed(() => Math.max(1, Math.ceil(rows.value.length / pageSize)));
const pageRows = computed(() => rows.value.slice((page.value - 1) * pageSize, page.value * pageSize));
const value = computed<CollectionValue>(() => ({
  title: 'Knowledge bases',
  headingLevel: 2,
  search: { query: props.query, label: 'Search knowledge bases', size: 'md', disabled: props.state === 'loading' || props.state === 'access-denied' },
  filterSet: {
    fields: filterFields.value,
    value: filterValue.value,
    label: 'Filter knowledge bases',
    disabled: props.state !== 'ready',
  },
  primaryAction: { id: 'create', label: 'Create Knowledge Base', disabled: props.state !== 'ready' },
  ...(props.state === 'ready' && pageCount.value > 1 ? { pagination: { page: page.value, pageCount: pageCount.value } } : {}),
  result: props.state === 'ready' && !rows.value.length && (props.query.trim() || props.groups.length)
    ? { state: 'no-results', heading: 'No matching knowledge bases.' }
    : { state: 'ready' },
}));
watch(() => [props.query, props.groups, props.sort] as const, () => { page.value = 1; });
watch(pageCount, count => { page.value = Math.min(page.value, count); });
const columnValues: Record<KnowledgeBaseSortField, (row: KnowledgeBaseSummary) => unknown> = {
  name: row => row.name,
  description: row => row.description || '—',
  group: row => row.group || 'Uncategorized',
  files: row => row.files,
  chunks: row => row.chunks,
  updatedAt: row => row.updatedAt,
};
const columns: DataTableColumn<KnowledgeBaseSummary>[] = [
  ...knowledgeBaseColumns.map<DataTableColumn<KnowledgeBaseSummary>>(column => ({
    id: column.field,
    label: column.label,
    value: columnValues[column.field],
    sortable: true,
    identity: column.field === 'name',
    pinned: column.field === 'name',
    responsivePriority: column.responsivePriority,
    ...(column.field !== 'name' ? { width: '1%' } : {}),
    ...(column.minWidth ? { minWidth: column.minWidth } : {}),
    alignment: column.field === 'files' || column.field === 'chunks' ? 'end' : undefined,
  })),
  {id:'availability',label:'Availability',value:row=>row.availability?.enabled,minWidth:'8rem',responsivePriority:'primary'},
  {id:'createdIn',label:'Created in',value:row=>row.availability?.createdIn,minWidth:'8rem',responsivePriority:'secondary'},
  // eslint-disable-next-line acorn/no-actions-column-header -- DataTable requires a label and actions:true visually hides it; table-guidance verifies the rendered header.
  { id: 'actions', label: 'Actions', value: () => '', actions: true, width: '1%', minWidth: '2rem', alignment: 'end', responsivePriority: 'primary' },
];
const table = computed<DataTableValue<KnowledgeBaseSummary>>(() => ({
  label: 'Knowledge Bases', rows: pageRows.value, rowKey: row => row.id, columns:props.records.some(row=>row.availability)?columns:columns.filter(c=>c.id!=='availability'&&c.id!=='createdIn'),
  identitySize: 'compact', priorityOverflow: 'scroll', captionVisibility: 'visually-hidden',
  sort: props.sort ? { columnId: props.sort.field, direction: props.sort.direction } : null,
  result: props.state === 'loading' ? { status: 'loading', message: 'Loading knowledge bases…' } : props.state === 'error' ? { status: 'error', message: 'Couldn’t load knowledge bases.' } : { status: 'ready' },
  emptyMessage: 'No knowledge bases yet.',
  rowActivation: true,
  rowDividers: 'header-only',
  responsive: 'priority',
}));
function updateQuery(event: CustomEvent<CollectionQueryRequestDetail>) { emit('query', event.detail.query); }
function clearFilters() {
  collection.value?.element?.querySelector<HTMLInputElement>('input[role="searchbox"]')?.focus({ preventScroll: true });
  emit('query', '');
  emit('groups', []);
}
function collectionAction(event: CustomEvent<CollectionActionRequestDetail>) {
  if (props.state !== 'ready' || event.detail.id !== 'create') return;
  const source = collection.value?.element?.querySelector<HTMLButtonElement>('[data-acorn-collection-actions] acorn-button[variant="primary"] > button');
  if (source) emit('create', source);
}
function changePage(event: CustomEvent<PaginationPageRequestDetail>) {
  const next = event.detail.page;
  if (props.state !== 'ready' || !Number.isSafeInteger(next) || next < 1 || next > pageCount.value) return;
  page.value = next;
}
function toggleSort(column: DataTableHeaderContext<KnowledgeBaseSummary>['column'], request: DataTableHeaderContext<KnowledgeBaseSummary>['requestSort']) {
  if (props.state !== 'ready' || !column.sortable) return;
  const next: DataTableSort['direction'] | null = props.sort?.field !== column.id ? 'asc' : props.sort.direction === 'asc' ? 'desc' : null;
  request(next);
}
function acceptSort(event: CustomEvent<DataTableSort | null>) {
  if (props.state !== 'ready') return;
  page.value = 1;
  emit('sort', event.detail ? { field: event.detail.columnId as KnowledgeBaseSortField, direction: event.detail.direction } : null);
}
const dateFormat = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });
</script>
<template>
  <AcornCollection ref="collection" :value="value" @collection-query-request="updateQuery"
    @collection-clear-request="clearFilters" @collection-filter-change-request="updateGroup"
    @collection-action-request="collectionAction" @pagination-page-request="changePage">
    <!-- eslint-disable-next-line acorn/require-native-collection-filters -- Creation activity opens recovery details. The group filter already uses filterSet. -->
    <template #filters>
      <AcornButton v-if="canRecover" variant="ghost" size="xs">
        <button type="button" :disabled="state !== 'ready'" @click="emit('activity', $event.currentTarget as HTMLButtonElement)">Creation activity</button>
      </AcornButton>
    </template>
    <ReadFailureAlert v-if="state === 'access-denied'" message="You don’t have permission to view Knowledge Bases in this workspace. Ask your workspace administrator for access." hide-action />
    <KnowledgeBaseDataTable v-else ref="tableElement" class="kb-table" stable-columns :value="table" @data-table-sort-request="acceptSort" @data-table-retry-request="retry">
      <template #header="{ column, sort: activeSort, requestSort }">
        <button v-if="column.sortable" type="button" data-acorn-table-header-action :disabled="state !== 'ready'" :title="`Sort by ${column.label.toLowerCase()}`" @click="toggleSort(column, requestSort)">{{ column.label }}<AppIcon :name="activeSort?.columnId === column.id ? activeSort.direction === 'asc' ? 'action.sort-asc' : 'action.sort-desc' : 'action.sort'" /></button>
        <span v-else class="sr-only">{{ column.label }}</span>
      </template>
      <template #cell="{ row, columnId, value }">
        <template v-if="columnId === 'name'"><span class="kb-name-cell"><TableRecordIdentity class="kb-identity" :name="row.name" :description="row.group || 'Uncategorized'" :action-label="`Open ${row.name}`" icon="page.knowledge-bases" :record-icon="row" @activate="emit('select',row,$event.currentTarget as HTMLButtonElement)" /><AcornBadge v-if="knowledgeBaseStatus(row).label !== 'Ready'" size="sm" :tone="knowledgeBaseStatus(row).tone">{{ knowledgeBaseStatus(row).label }}</AcornBadge></span></template>
        <template v-else-if="columnId === 'description'"><span class="kb-summary" data-acorn-table-description :title="String(value)">{{ value }}</span></template>
        <template v-else-if="columnId === 'group'"><span class="kb-group" :title="String(value)">{{ value }}</span></template>
        <template v-else-if="columnId === 'files' || columnId === 'chunks'"><span data-acorn-table-numeric>{{ value }}</span></template>
        <template v-else-if="columnId === 'updatedAt'"><time v-if="row.updatedAt" :datetime="row.updatedAt" :title="row.updatedAt">{{ dateFormat.format(new Date(row.updatedAt)) }}</time><span v-else>—</span></template>
        <ResourceAvailability v-else-if="columnId==='availability' && row.availability" :name="row.name"
          :enabled="row.availability.enabled" :source="{...row.availability,local:false}"
          :disabled="availabilityBusy||!row.availability.editable||availabilityBlocked?.(row.id)||blockedKbIds?.has(row.id)"
          :reason="!row.availability.editable?'Only an administrator where this knowledge base was created can change availability.':undefined"
          @save="emit('availability',row,$event)" />
        <span v-else-if="columnId==='createdIn'">{{value}}</span>
        <TableRowActions v-else-if="columnId === 'actions'" :name="row.name" :actions="rowActions(row)"
          @select="(action, source) => selectAction(row, action, source)" />
      </template>
      <template #state="{ kind, message, requestRetry }">
        <CollectionLoadingState v-if="kind === 'loading'" :message="message" />
        <template v-else-if="kind === 'error'"><AcornText size="sm" role="alert"><p>{{ message }}</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="requestRetry">Retry</button></AcornButton></template>
        <AcornEmptyState v-else><template #heading><AcornHeading size="sm"><h3>{{ message }}</h3></AcornHeading></template></AcornEmptyState>
      </template>
    </KnowledgeBaseDataTable>
  </AcornCollection>
  <Teleport to="body"><AcornConfirmationDialog v-if="pendingDeletion" :open="deleteOpen" :final-focus-element="deleteFinalFocus" @confirmation-action="decideDelete"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Delete knowledge base?</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornText size="sm"><p data-acorn-confirmation-dialog-message>This permanently removes {{ pendingDeletion.name }} from the catalog. You can’t undo this.</p></AcornText></div><footer class="kb-delete-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton><AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Delete knowledge base</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
</template>
<style scoped>
.kb-table { inline-size: 100%; }
.kb-name-cell { display: flex; align-items: center; gap: var(--acorn-space-sm); min-inline-size: 0; max-inline-size: min(100%, var(--collection-primary-cell-max-width)); }
.kb-identity { display: flex; flex: 1 1 auto; inline-size: auto; max-inline-size: 100%; min-inline-size: 0; }
.kb-summary { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; line-clamp: 2; overflow: hidden; max-inline-size: 18rem; }
.kb-group { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.kb-group { max-inline-size: 12rem; }
.kb-delete-actions { display:flex;justify-content:flex-end;flex-wrap:wrap;gap:var(--acorn-space-sm); }
</style>

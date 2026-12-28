<script lang="ts">
const catalogViews=new Map<string,{query:string;filters:import('@es-agentflow/acorn-ui-vue').FilterSetValue;sort:import('../../lib/tools-catalog').CatalogField;direction:'asc'|'desc'}>();
</script>
<script setup lang="ts">
import { holdStartupWhile } from "../../composables/startup-readiness";
import {useReadRecovery} from "../../composables/useReadRecovery";
import {retryRead} from "../../lib/read-recovery";
import { AcornHeading, AcornText } from "../AcornTypography";
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, useId, watch } from "vue";
import { AcornTooltip, AcornBadge, AcornBox, AcornConfirmationDialog, AcornCollection, AcornDataTable, AcornButton, AcornEmptyState, AcornMenu, AcornMenuItem, AcornStack, AcornSwitch } from "@es-agentflow/acorn-ui-vue";
import type { AcornDataTableInstance, CollectionQueryRequestDetail, CollectionValue, DataTableColumn, DataTableSort, DataTableValue, FilterSetChangeDetail, MenuSelectDetail } from "@es-agentflow/acorn-ui-vue";
import AppIcon from "../AppIcon.vue";
import TableRecordIdentity from "../tables/TableRecordIdentity.vue";
import { toolsSections, visibleCatalogRows } from "../../lib/tools-catalog";
import type { CatalogField, CatalogRow, ToolsCatalogRepository, ToolsSection } from "../../lib/tools-catalog";
import {toolsResourceKey,type ToolsHost} from '../../lib/tools-workspace';
import ToolsRecordsCollection from './ToolsRecordsCollection.vue';
import CollectionLoadingState from '../tables/CollectionLoadingState.vue';
import {ToolsOperationError} from '../../lib/tool-settings';
import {settleToolsFocus} from '../../lib/tools-focus';
import {beginToolWrite,finishToolWrite,pendingToolWrite} from '../../lib/tools-operation-outcomes';
import { choiceFilter, emptyFilters, filterChoices } from '../../lib/collection-filters';

const props = defineProps<{ section: ToolsSection; active: boolean; hostRefreshing?: boolean; titleActions: HTMLElement | null; repository: ToolsCatalogRepository; host: ToolsHost; contextKey: string; targetLabel: string; selectedToolId: string | null; moduleNotice?: string; moduleNoticeError?: boolean; integrationNotice?:string; integrationConnection?:(row:CatalogRow)=>string|null; mcpNotice?:string; mcpNoticeError?:boolean; hiddenMcpIds?:string[]; mcpRefreshing?:boolean; mcpRecovery?:boolean }>();
const emit = defineEmits<{ "select-tool": [tool: CatalogRow, source: HTMLButtonElement, fallback: HTMLInputElement | null]; 'tool-changed': [tool: CatalogRow]; 'open-module': [source: HTMLButtonElement]; 'retry-module-refresh': []; 'open-integration':[row:CatalogRow|null,source:HTMLElement,fallback:HTMLInputElement|null]; 'create-chat':[source:HTMLButtonElement]; 'refresh-mcp':[]; 'browse-mcp':[source:HTMLButtonElement,fallback:HTMLInputElement|null]; 'open-mcp':[row:CatalogRow|null,source:HTMLButtonElement,fallback:HTMLInputElement|null] }>();
const catalogAvailable=computed(()=>props.section==='mcp-servers'&&props.host.configurationScope!=='override'&&props.host.mcpCatalog?.list!==false&&typeof props.repository.listMcpCatalog==='function');
const customUnavailableReason=computed(()=>!props.host.permissions.manage?'Only an admin can add custom MCPs.':props.host.configurationScope==='override'?'Add custom MCPs at the tenant level.':'');
const recordCollection=ref<InstanceType<typeof ToolsRecordsCollection>|null>(null);
const definition = computed(() => toolsSections.find(section => section.id === props.section)!);
const records = shallowRef<CatalogRow[]>([]);
const state = ref<"idle" | "loading" | "ready" | "error">("idle");
const query = ref("");
const filters = ref(emptyFilters);
const typeLabels = { system: 'System', custom: 'Custom', 'custom-api': 'Custom API', toolkit: 'Toolkit', mcp: 'MCP' } as const;
const filterFields = computed(() => {
  const types = new Set(filterChoices(filters.value, 'type'));
  const groups = new Set(filterChoices(filters.value, 'group'));
  for (const row of records.value) {
    if (row.toolInfo) types.add(row.toolInfo.source);
    const group = row.group?.trim();
    if (group) groups.add(group);
  }
  const typeOptions = Object.entries(typeLabels).filter(([id]) => types.has(id)).map(([id, label]) => ({ id, label }));
  return [
    ...(typeOptions.length ? [choiceFilter('type', 'Type', typeOptions, { multiple: true, selectionSummary: '{count} types' })] : []),
    ...(groups.size ? [choiceFilter('group', 'Group', [...groups].sort().map(id => ({ id, label: id })), { search: 'local', multiple: true, searchLabel: 'Search groups' })] : []),
  ];
});
const hasFilters = computed(() => Boolean(query.value.trim() || filters.value.items.length));
const sortField = ref<CatalogField>("name");
const direction = ref<"asc" | "desc">("asc");
const retainedKey=()=>JSON.stringify([toolsResourceKey({key:props.contextKey,host:props.host}),props.section]);
const retained=catalogViews.get(retainedKey());if(retained){query.value=retained.query;filters.value=retained.filters;sortField.value=retained.sort;direction.value=retained.direction;}
watch([query,filters,sortField,direction],()=>catalogViews.set(retainedKey(),{query:query.value,filters:filters.value,sort:sortField.value,direction:direction.value}));
const retainedRecords=computed(()=>props.section==='mcp-servers'?records.value.filter(row=>!props.hiddenMcpIds?.includes(row.id)):props.section==='integrations'?records.value.map(row=>{const connection=props.integrationConnection?.(row);return connection?{...row,connection}:row;}):records.value);
const visibleRows = computed(() => {
  const types = filterChoices(filters.value, 'type'), groups = filterChoices(filters.value, 'group');
  const rows = retainedRecords.value.filter(row => (!types.length || types.includes(row.toolInfo?.source ?? ''))
    && (!groups.length || groups.includes(row.group?.trim() ?? '')));
  return visibleCatalogRows(rows, query.value, sortField.value, direction.value);
});
const loading = computed(() => state.value === "idle" || state.value === "loading" || state.value === "error" && catalogRead.pending.value);
const collection = ref<InstanceType<typeof AcornCollection> | null>(null);
const searchInput = computed<HTMLInputElement | null>(() => props.section === 'tools' ? collection.value?.element?.querySelector('input[role="searchbox"]') ?? null : recordCollection.value?.search() ?? null);
const ToolsDataTable = AcornDataTable as new () => AcornDataTableInstance<CatalogRow>;
const creationReason = computed(() => !props.host.permissions.manage ? 'Only an admin can add tools.' : props.host.configurationScope === 'override' ? 'Add tools at the tenant level.' : state.value === 'error' ? 'Reload tools before adding a tool.' : loading.value ? 'Wait for tools to finish loading.' : '');
const collectionValue = computed<CollectionValue>(() => ({
  title: 'Tools', placement: 'embedded', header: 'hidden', headingLevel: 1, search: { query: query.value, label: 'Search tools' },
  filterSet: { fields: filterFields.value, value: filters.value, label: 'Filter tools', disabled: loading.value || state.value === 'error' },
}));
const createButton = ref<HTMLButtonElement | null>(null);
const chatHelpId = useId();
function createTool(event: CustomEvent<MenuSelectDetail>) {
  if (creationReason.value || !createButton.value) return;
  if (event.detail.value === 'upload') emit('open-module', createButton.value);
  else if (event.detail.value === 'chat' && props.host.authoring?.send !== false) emit('create-chat', createButton.value);
}
const toolColumns: DataTableColumn<CatalogRow>[] = [
  { id: 'name', label: 'Name', value: row => row.name, identity: true, sortable: true, minWidth: '10rem', responsivePriority: 'primary' },
  { id: 'description', label: 'Description', value: row => row.description, minWidth: '14rem', responsivePriority: 'tertiary' },
  { id: 'enabled', label: 'Enabled', value: row => row.enabled, sortable: true, minWidth: '6.5rem', width: '1%', responsivePriority: 'primary' },
  { id: 'group', label: 'Group', value: row => row.group || 'None', sortable: true, minWidth: '10rem', width: '1%', responsivePriority: 'secondary' },
  { id: 'type', label: 'Type', value: row => row.toolInfo ? typeLabels[row.toolInfo.source] : '—', minWidth: '7rem', width: '1%', responsivePriority: 'secondary' },
];
const toolTableValue = computed<DataTableValue<CatalogRow>>(() => ({ label: 'Tools', rows: visibleRows.value, rowKey: row => row.id, columns: toolColumns,
  sort: { columnId: sortField.value, direction: direction.value }, responsive: 'priority', identitySize: 'compact', captionVisibility: 'visually-hidden', rowDividers: 'header-only', rowActivation: true,
  result: loading.value ? { status: 'loading', message: 'Loading tools…' } : state.value === 'error' ? { status: 'error', message: 'Couldn’t load tools' } : { status: 'ready' },
  emptyMessage: hasFilters.value ? 'No matching tools' : 'No tools yet',
}));
function queryRequest(event: CustomEvent<CollectionQueryRequestDetail>) { query.value = event.detail.query; }
function clearFilters() { filters.value = emptyFilters; query.value = ''; }
function toolSort(event: CustomEvent<DataTableSort | null>) { if (!event.detail || loading.value || state.value === 'error') return;sortField.value = event.detail.columnId as CatalogField;direction.value = event.detail.direction; }
let request: AbortController | null = null;
const availability = shallowRef<{ row: CatalogRow; enabled: boolean; control: HTMLInputElement } | null>(null), availabilityReturn = shallowRef<HTMLInputElement | null>(null), changingAvailability = ref<string | null>(null), availabilityError = ref('');
let availabilityRequest: AbortController | null = null;
function requestAvailability(event: Event, row: CatalogRow) {
  const control = event.target as HTMLInputElement;control.checked = row.enabled === 'Enabled';
  if (!props.host.permissions.manage || props.host.configurationScope==='override'||pendingToolWrite({key:props.contextKey,host:props.host},row.id)||changingAvailability.value) return;
  availabilityReturn.value = control;availability.value = { row, enabled: row.enabled !== 'Enabled', control };availabilityError.value = '';
}
async function changeAvailability() {
  const pending = availability.value;if (!pending || changingAvailability.value) return;
  availability.value = null;changingAvailability.value = pending.row.id;
  const current = availabilityRequest = new AbortController();
  const change = (enabled: boolean) => { records.value = records.value.map(row => row.id === pending.row.id ? { ...row, enabled: enabled ? 'Enabled' : 'Disabled' } : row); };
  const captured={key:props.contextKey,host:props.host};beginToolWrite(captured,{id:pending.row.id,stage:'availability',expected:{enabled:pending.enabled}});change(pending.enabled);
  try {
    const result = await props.repository.setToolAvailability({ key: props.contextKey, host: props.host }, pending.row.id, pending.enabled, current.signal);
    finishToolWrite(captured,pending.row.id);if (current !== availabilityRequest || current.signal.aborted) return;
    change(result.enabled);const row = records.value.find(row => row.id === result.id);if (row) emit('tool-changed', row);
  } catch (reason) {
    if (current !== availabilityRequest || current.signal.aborted) return;
    if(reason instanceof ToolsOperationError&&reason.status!==202)finishToolWrite(captured,pending.row.id);change(pending.row.enabled === 'Enabled');availabilityError.value = reason instanceof Error ? reason.message : 'Could not change availability.';
  } finally { if (current === availabilityRequest && !current.signal.aborted) changingAvailability.value = null; }
}

const catalogRead = useReadRecovery<CatalogRow[]>(() => props.active);

function retryCatalog() {
  if (catalogRead.failed.value) catalogRead.retry();
  else void load();
}

function applyRows(result: CatalogRow[]) {
  for(const row of result){const outcome=pendingToolWrite({key:props.contextKey,host:props.host},row.id);if(outcome?.stage==='availability'&&outcome.expected?.enabled===(row.enabled==='Enabled'))finishToolWrite({key:props.contextKey,host:props.host},row.id);}
  records.value = result;
  state.value = "ready";
}
function adoptRecords(result: CatalogRow[]) {
  request?.abort();
  request = null;
  catalogRead.cancel();
  applyRows(result);
}
function failLoad() {
  request?.abort();
  request = null;
  catalogRead.cancel();
  records.value = [];
  state.value = "error";
}

async function load(rethrow = false): Promise<CatalogRow[]> {
  const focusSearch=searchInput.value;
  const restoreSearch=Boolean(focusSearch&&document.activeElement===focusSearch);
  request?.abort();
  catalogRead.cancel();
  const repository = props.repository, section = props.section, context = { ...props.host, contextKey: props.contextKey };
  if(props.section==='integrations'&&props.host.integrations?.list===false){records.value=[];state.value='ready';if(rethrow)throw new Error('Integration catalog unavailable.');return [];}
  if (!rethrow) {
    const initial = repository.consumeInitialList?.(section, context) ?? null;
    if (initial !== null) {
      applyRows(initial);
      return initial;
    }
    const cached = repository.cachedList?.(section, context) ?? null;
    if (cached !== null) {
      applyRows(cached);
      if (props.hostRefreshing) return cached;
    }
    if (state.value === "idle" && props.hostRefreshing) return [];
  }
  const current = request = new AbortController();
  const retained = !rethrow && state.value === "ready";
  if (!retained) state.value = "loading";
  const read = async (signal: AbortSignal) => {
    const result = await repository.list(section, AbortSignal.any([signal, current.signal]), context);
    if (current !== request || signal.aborted || current.signal.aborted) return [];
    applyRows(result);
    await nextTick();await settleToolsFocus(focusSearch,restoreSearch,()=>current===request&&!current.signal.aborted&&props.active);
    return result;
  };
  try {
    return rethrow ? await retryRead(read, current.signal) : await catalogRead.start(read);
  } catch (reason) {
    if (current !== request || current.signal.aborted) return [];
    records.value = [];
    state.value = "error";
    if (rethrow) throw reason;
    return [];
  }
}
async function refreshMcpServers(){const pending=load(true),owner=request;const result=await pending;if(request!==owner||owner?.signal.aborted||state.value!=='ready')throw new Error('Saved MCPs could not be verified.');return result;}


function sort(field: CatalogField,requested?:"asc"|"desc") {
  direction.value = requested??(sortField.value === field && direction.value === "asc" ? "desc" : "asc");
  sortField.value = field;
}

function changeFilters(event: CustomEvent<FilterSetChangeDetail>) {
  if (event.detail.validation.valid) filters.value = event.detail.value;
}

function openTool(row: CatalogRow, source: HTMLButtonElement) {
  emit("select-tool", row, source, searchInput.value);
}

function tone(value: unknown): "success" | "warning" | "danger" | "neutral" {
  if (["Enabled", "Active", "Passed", "Installed", "Passed this session"].includes(String(value))) return "success";
  if (value === "Failed" || value === "Failed this session") return "danger";
  return "neutral";
}

watch(() => props.active, active => {
  if (active && state.value === "idle") void load();
  else if (!active && state.value === "loading") {
    request?.abort();
    request = null;
    state.value = "idle";
  }
}, { immediate: true });
watch(() => props.hostRefreshing, refreshing => {
  if (!refreshing && props.active && state.value === "idle") void load();
});
onBeforeUnmount(() => { request?.abort(); request = null;availabilityRequest?.abort();availabilityRequest = null; });
defineExpose({adoptRecords,failLoad,mcpServers:records,mcpServersReady:computed(()=>state.value==='ready'),refreshMcpServers, focusSearch:()=>props.section === 'tools' ? collection.value?.element?.focus({preventScroll:true}) : recordCollection.value?.focusSearch(),refresh: () => load(true),pending:computed(()=>Boolean(changingAvailability.value)) });
holdStartupWhile(() => props.active && loading.value && (props.section !== "integrations" || props.host.integrations?.list !== false));
</script>

<template>
  <AcornStack>
    <ToolsRecordsCollection v-if="section!=='tools'" ref="recordCollection" :title-actions="active ? titleActions : null" :catalog-available="catalogAvailable" :custom-unavailable-reason="customUnavailableReason" :section="section" :rows="visibleRows" :query="query" :state="state" :sort-field="sortField" :direction="direction" :can-add="host.permissions.manage&&host.configurationScope!=='override'&&(section!=='integrations'||host.integrations?.create!==false&&host.integrations?.list!==false)" :add-disabled-reason="section==='integrations'&&!host.permissions.manage?'Only an admin can add integrations.':section==='integrations'&&host.configurationScope==='override'?'Add integrations at the tenant level.':undefined" :unavailable="section==='integrations'&&host.integrations?.list===false" :refreshing="Boolean(mcpRefreshing)" :recovery="section==='mcp-servers'&&Boolean(mcpRecovery)" @open-integration-row="(row,source)=>emit('open-integration',row,source,searchInput)" @query="query=$event" @sort="sort" @retry="retryCatalog" @refresh="emit('refresh-mcp')" @open="(row,source,fallback)=>section==='mcp-servers'?emit('open-mcp',row,source,fallback):emit('open-integration',row,source,fallback)" @catalog="(source,fallback)=>emit('browse-mcp',source,fallback)"><template #workspace-controls><slot name="workspace-controls"/><AcornText v-if="section==='integrations'&&integrationNotice" size="sm" role="status"><p>{{integrationNotice}}</p></AcornText></template></ToolsRecordsCollection>
    <template v-else>
      <Teleport v-if="active && titleActions" :to="titleActions">
          <AcornMenu label="Create tool" placement="bottom-end" @menu-select="createTool">
            <AcornTooltip><AcornButton variant="primary"><button ref="createButton" type="button" data-acorn-menu-trigger :aria-disabled="creationReason ? 'true' : undefined">Create<AppIcon name="action.dropdown" data-acorn-button-icon="end" /></button></AcornButton><template #content><span>{{ creationReason }}</span></template></AcornTooltip>
            <div data-acorn-menu-content hidden>
              <AcornMenuItem value="chat" aria-label="Create via chat" :disabled="Boolean(creationReason) || host.authoring?.send === false" :aria-describedby="host.authoring?.send === false ? chatHelpId : undefined"><AppIcon name="action.chat" /><span>Create via chat<AcornText v-if="host.authoring?.send === false" size="sm" tone="secondary"><span :id="chatHelpId">Tool authoring is unavailable in this workspace.</span></AcornText></span></AcornMenuItem>
              <AcornMenuItem value="upload" :disabled="Boolean(creationReason)"><AppIcon name="action.upload" /><span>Upload tool</span></AcornMenuItem>
            </div>
          </AcornMenu>
      </Teleport>
      <AcornCollection ref="collection" :value="collectionValue" @collection-query-request="queryRequest" @collection-filter-change-request="changeFilters" @collection-clear-request="clearFilters">
        <ToolsDataTable :value="toolTableValue" @data-table-sort-request="toolSort" @data-table-retry-request="retryCatalog">
          <template #header="{ column, sort: activeSort, requestSort }"><button v-if="column.sortable" type="button" data-acorn-table-header-action :disabled="loading || state === 'error'" @click="requestSort(activeSort?.columnId === column.id && activeSort.direction === 'asc' ? 'desc' : 'asc')">{{ column.label }}<AppIcon :name="activeSort?.columnId === column.id ? activeSort.direction === 'asc' ? 'action.sort-asc' : 'action.sort-desc' : 'action.sort'" /></button><span v-else>{{ column.label }}</span></template>
          <template #cell="{ row, columnId, value }">
            <TableRecordIdentity v-if="columnId === 'name'" :id="'tool-manage-'+row.id" :name="row.name" icon="page.tools" :record-icon="row" :action-label="`View ${row.name}`" :aria-expanded="selectedToolId === row.id" :aria-controls="selectedToolId === row.id ? 'tool-details-panel' : undefined" @activate="openTool(row, $event.currentTarget as HTMLButtonElement)" />
            <AcornText v-else-if="columnId === 'description'" class="tools-table-description" :max-lines="2" expandable expansion="tooltip"><span data-acorn-table-description>{{ value }}</span></AcornText>
            <AcornSwitch v-else-if="columnId === 'enabled' && host.permissions.manage && host.configurationScope !== 'override' && row.toolInfo" size="sm"><input :id="`tool-availability-${row.id}`" type="checkbox" role="switch" :aria-label="`${row.name} availability`" :checked="row.enabled === 'Enabled'" :disabled="changingAvailability === row.id || Boolean(pendingToolWrite({key:contextKey,host},row.id))" @change="requestAvailability($event,row)"></AcornSwitch>
            <AcornBadge v-else-if="columnId === 'enabled'" :tone="tone(value)" size="sm">{{ value }}</AcornBadge><span v-else>{{ value }}</span>
          </template>
          <template #state="{kind,message,requestRetry}">
            <CollectionLoadingState v-if="kind === 'loading'" :message="message" />
            <div v-else class="tools-feedback">
              <template v-if="kind === 'error'"><AcornHeading size="sm"><h3>{{ message }}</h3></AcornHeading><AcornText size="sm"><p>Try loading the list again.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="requestRetry">Reload tool list</button></AcornButton></template>
              <AcornEmptyState v-else :value="{
                heading: message,
                headingLevel: 3,
                description: hasFilters ? 'Try a different search or group.' : definition.description,
              }" />
            </div>
          </template>
        </ToolsDataTable>
      </AcornCollection>
      <slot name="workspace-controls"/>
      <template v-if="section === 'tools' && moduleNotice"><AcornText size="sm" :role="moduleNoticeError ? 'alert' : 'status'"><p>{{ moduleNotice }}</p></AcornText><AcornButton v-if="moduleNoticeError" variant="secondary" size="sm"><button type="button" @click="$emit('retry-module-refresh')">Retry tool list</button></AcornButton></template>
    </template>
    <AcornText v-if="changingAvailability" size="sm" role="status"><p>Changing tenant availability… The requested value is pending.</p></AcornText>
    <AcornText v-if="availabilityError" size="sm" role="alert"><p>{{ availabilityError }}</p></AcornText>
    <AcornText v-if="section==='mcp-servers'&&mcpNotice" size="sm" :role="mcpNoticeError?'alert':'status'"><p>{{mcpNotice}}</p></AcornText>
  </AcornStack>
  <Teleport to="body"><AcornConfirmationDialog v-if="section === 'tools' && active" :open="Boolean(availability)" :final-focus-element="availabilityReturn" hide-header-close @confirmation-action="$event.detail.action === 'confirm' ? changeAvailability() : availability = null"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>{{ availability?.enabled ? 'Enable' : 'Disable' }} {{ availability?.row.name }}?</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Change tenant catalog availability for {{ targetLabel }}. Existing agent assignments are preserved.</p></AcornText></AcornBox></div><footer class="tool-settings-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton><AcornButton variant="primary" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>{{ availability?.enabled ? 'Enable' : 'Disable' }} {{ availability?.row.name }}</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
</template>

<script setup lang="ts">
import{computed,ref,shallowRef,watch}from'vue';
import{AcornBox,AcornButton,AcornDataTable,AcornDialog,AcornInformationList,AcornMenu,AcornMenuItem,AcornModelChip,AcornPagination,AcornStack}from'@esconsulting-io/acorn-ui-vue';
import type{DataTableSort,DataTableValue,DataTableColumn,AcornDataTableInstance,PaginationPageRequestDetail}from'@esconsulting-io/acorn-ui-vue';
import{AcornHeading}from'../AcornTypography';
import AppIcon from '../AppIcon.vue';
import ReportEmptyState from '../reports/ReportEmptyState.vue';
import TableRecordIdentity from'../tables/TableRecordIdentity.vue';
import{usageCount,usageDuration,type UsageHost}from'../../lib/usage';
import{usageSorted,type UsageRow,type UsageColumn}from'../../lib/usage-tables';
import{formatCompactRelativeTime}from'../../lib/relative-time';
const props=defineProps<{rows:UsageRow[];modelRows?:boolean;columns:UsageColumn[];label:string;presentation:UsageHost['presentation'];loading?:boolean;emptyMessage:string;fitColumns?:boolean}>();
const DataTable=AcornDataTable as new()=>AcornDataTableInstance<UsageRow>;
const sort=ref<DataTableSort|null>(null),page=ref(1);
const paged=computed(()=>props.presentation==='scoped'&&props.rows.length>20),pages=computed(()=>Math.max(1,Math.ceil(props.rows.length/20)));
const ordered=computed(()=>usageSorted(props.rows,sort.value,props.columns));
const comparisonColumns = new Set(['success_rate', 'p95_duration_ms', 'avg_duration_ms', 'total_tokens']);
const compactMinimum: Record<UsageColumn['format'], string> = {
  text: '4.5rem', count: '3rem', duration: '3.5rem', percent: '3.5rem', timestamp: '3.75rem',
};
const columns = computed<DataTableColumn<UsageRow>[]>(() => props.columns.map(column => {
  const { id, label, identity, format } = column;
  const alignment = format === 'text' || format === 'timestamp' ? 'start' : 'end';
  const shared = { id, label, value: (row: UsageRow) => row[id], identity, sortable: true, alignment } as const;
  if (!props.fitColumns) return { ...shared, minWidth: identity ? '16rem' : format === 'text' ? '9rem' : '8rem' };

  const primary = identity || id === 'requests' || id === 'calls';
  return {
    ...shared,
    minWidth: identity ? '6.25rem' : compactMinimum[format],
    responsivePriority: primary ? 'primary' : comparisonColumns.has(id) ? 'secondary' : 'tertiary',
  };
}));
const table = computed<DataTableValue<UsageRow>>(() => ({
  label: props.label,

  identitySize: 'compact', captionVisibility: 'visually-hidden',

  rows: props.loading ? [] : paged.value ? ordered.value.slice((page.value - 1) * 20, page.value * 20) : ordered.value,
  rowKey: row => row.key,
  columns: columns.value,
  sort: sort.value,
  emptyMessage: props.emptyMessage,
  result: props.loading ? { status: 'loading', message: 'Loading usage data…' } : { status: 'ready' },
  ...(props.fitColumns ? { density: 'compact', responsive: 'priority' } : {}),
}));
const detailsOpen = ref(false);
const detailsKey = ref<string>();
const returnFocus = shallowRef<HTMLElement | null>(null);
const detailsRow = computed(() => props.rows.find(row => row.key === detailsKey.value));
const detailColumns = computed(() => props.columns.filter(column => !column.identity));
function openDetails(row: UsageRow, event: MouseEvent) {
  returnFocus.value = event.currentTarget as HTMLElement;
  detailsKey.value = row.key;
  detailsOpen.value = true;
}

const columnById = computed(() => new Map(props.columns.map(column => [column.id, column])));
watch(detailsRow, row => { if (!row) detailsOpen.value = false; });
function format(value:unknown,id:string){const c=columnById.value.get(id);if(value==null)return'—';if(c?.format==='duration')return usageDuration(value as number);if(c?.format==='percent')return`${Number(value).toFixed(1)}%`;if(c?.format==='count')return usageCount(value as number);if(c?.format==='timestamp'){const n=Date.parse(String(value));if(!Number.isFinite(n))return'—';return formatCompactRelativeTime(n);}return String(value);}

function changeSort(e:CustomEvent<DataTableSort|null>){sort.value=e.detail;page.value=1;}
function changePage(e:CustomEvent<PaginationPageRequestDetail>){page.value=Math.max(1,Math.min(pages.value,e.detail.page));}
watch(pages,()=>{page.value=Math.min(page.value,pages.value);});
</script>
<template>
  <AcornStack :class="{ 'usage-fit-table': fitColumns }">
    <DataTable :data-responsive-table-policy="fitColumns ? undefined : label === 'By user' ? 'usageUsers' : 'usageAgents'" :value="table" @data-table-sort-request="changeSort">
      <template v-if="!loading" #state="{ message }">
        <ReportEmptyState :value="{ heading: message, headingLevel: 4 }" />
      </template>
      <template v-if="fitColumns" #header="{ column, sort: activeSort, requestSort }">
        <AcornMenu :label="`${column.label} sorting`" placement="bottom-end"
          @menu-select="requestSort($event.detail.value === 'asc' ? 'asc' : $event.detail.value === 'desc' ? 'desc' : null)">
          <button type="button" data-acorn-menu-trigger data-acorn-table-header-action
            :aria-label="`Sort by ${column.label}`" :disabled="loading">
            <span class="usage-sort-label">{{ column.label }}</span>
            <AppIcon :name="activeSort?.columnId === column.id
              ? activeSort.direction === 'asc' ? 'action.sort-asc' : 'action.sort-desc'
              : 'action.dropdown'" />
          </button>
          <div data-acorn-menu-content>
            <AcornMenuItem value="asc"><AppIcon name="action.sort-asc" />Sort ascending</AcornMenuItem>
            <AcornMenuItem value="desc"><AppIcon name="action.sort-desc" />Sort descending</AcornMenuItem>
            <AcornMenuItem value="clear" :disabled="activeSort?.columnId !== column.id"><AppIcon name="action.reset" />Clear sorting</AcornMenuItem>
          </div>
        </AcornMenu>
      </template>
      <template #cell="{ row, column, columnId, value }">
        <AcornButton v-if="fitColumns && modelRows && column.identity && typeof row.model === 'string' && row.model.trim()"
          variant="ghost" size="xs" class="usage-entity-name">
          <button type="button" :aria-label="`Usage details for ${value ?? 'Unknown'}`" @click="openDetails(row, $event)">
            <AcornModelChip :model="row.model" :provider="typeof row.provider === 'string' ? row.provider : undefined"
              :label="String(value ?? 'Unknown')" presentation="inline" />
          </button>
        </AcornButton>
        <div v-else-if="fitColumns && column.identity" class="usage-entity-name">
          <TableRecordIdentity :name="String(value ?? 'Unknown')" icon="page.usage"
            :action-label="`Usage details for ${value ?? 'Unknown'}`" @activate="openDetails(row, $event)" />
        </div>
        <AcornModelChip v-else-if="modelRows && column.identity && typeof row.model === 'string' && row.model.trim()"
          :model="row.model" :provider="typeof row.provider === 'string' ? row.provider : undefined" :label="String(value ?? 'Unknown')" presentation="inline" />
        <TableRecordIdentity v-else-if="column.identity" :name="String(value ?? 'Unknown')" icon="page.usage" />

        <span v-else :class="{ 'usage-cell-value': fitColumns }"
          :data-acorn-table-numeric="column.alignment === 'end' ? '' : undefined">{{ format(value, columnId) }}</span>

      </template>
    </DataTable>
    <AcornPagination v-if="paged && !loading" :page="page" :page-count="pages" :label="`${label} pages`"
      navigation="text" size="sm" @pagination-page-request="changePage" />
  </AcornStack>
  <AcornDialog v-if="fitColumns" :open="detailsOpen" controlled :final-focus-element="returnFocus"
    @dialog-open-change="detailsOpen = $event.detail.open">
    <section data-acorn-dialog-content>
      <header>
        <AcornHeading size="sm"><h2 data-acorn-dialog-title>{{ detailsRow?.identity ?? 'Usage details' }}</h2></AcornHeading>
      </header>
      <div data-acorn-dialog-body>
        <AcornBox>
          <AcornInformationList v-if="detailsRow">
            <dl :aria-label="`${label} metrics`">
              <div v-for="column in detailColumns" :key="column.id">
                <dt>{{ column.label }}</dt>
                <dd class="usage-compact-value">{{ format(detailsRow[column.id], column.id) }}</dd>
              </div>
            </dl>
          </AcornInformationList>
        </AcornBox>
      </div>
    </section>
  </AcornDialog>
</template>

<style scoped>
.usage-fit-table { container-type: inline-size; }
.usage-entity-name { min-inline-size: 0; max-inline-size: clamp(5.75rem, 33cqi, 12rem); }
.usage-sort-label { white-space: normal; }
.usage-cell-value,
.usage-compact-value { overflow-wrap: anywhere; white-space: normal; }
</style>

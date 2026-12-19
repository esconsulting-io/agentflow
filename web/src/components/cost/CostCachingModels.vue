<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { AcornDataTable, AcornModelChip, AcornPagination, AcornReportCard, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import type { AcornDataTableInstance, DataTableColumn, DataTableSort, DataTableValue } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import ReportEmptyState from '../reports/ReportEmptyState.vue';
import { compareCachingCosts, type CostCachingModel } from '../../lib/cost-caching';
import { costReportMoney } from '../../lib/cost-report-formatting';
import { costCount, type CostRange } from '../../lib/cost';
import { withModelLabels } from '../../lib/model-display';

const props = defineProps<{ rows: CostCachingModel[]; incomplete: boolean; range: CostRange; loading: boolean }>();
type ModelRow = CostCachingModel & { label: string };
const ModelsTable = AcornDataTable as new () => AcornDataTableInstance<ModelRow>;
const defaultSort: DataTableSort = { columnId: 'cost', direction: 'desc' };
const sort = ref<DataTableSort>(defaultSort);
const page = ref(1);
const pageSize = 20;
const pages = computed(() => Math.max(1, Math.ceil(props.rows.length / pageSize)));

const metricColumns = [
  { id: 'hitRate', label: 'Cache hit rate' },
  { id: 'cost', label: 'Cost' },
  { id: 'calls', label: 'Calls' },
  { id: 'input', label: 'Input' },
  { id: 'uncached', label: 'Uncached' },
  { id: 'reads', label: 'Cache reads' },
  { id: 'writes', label: 'Cache writes' },
  { id: 'reasoning', label: 'Reasoning' },
  { id: 'output', label: 'Output' },
] as const;

const columns: DataTableColumn<ModelRow>[] = [
  { id: 'model', label: 'Model', identity: true, minWidth: '12rem', value: row => row.label, sortable: true },
  ...metricColumns.map(({ id, label }): DataTableColumn<ModelRow> => ({
    id, label, value: row => row[id], sortable: true, alignment: 'end',
  })),
];

const ordered = computed(() => {
  const { columnId, direction } = sort.value;
  const column = columns.find(item => item.id === columnId)!;
  return withModelLabels(props.rows).sort((a, b) => {
    const left = column.value?.(a), right = column.value?.(b);
    const missingLeft = left == null && (columnId !== 'cost' || a.exactCost === null);
    const missingRight = right == null && (columnId !== 'cost' || b.exactCost === null);
    if (missingLeft !== missingRight) return missingLeft ? 1 : -1;
    const order = columnId === 'cost' ? compareCachingCosts(a, b)
      : typeof left === 'number' && typeof right === 'number' ? left - right
      : String(left ?? '').localeCompare(String(right ?? ''));
    return order * (direction === 'desc' ? -1 : 1) || a.key.localeCompare(b.key);
  });
});

const table = computed<DataTableValue<ModelRow>>(() => ({
  label: 'Model efficiency', identitySize: 'compact', captionVisibility: 'visually-hidden', density: 'compact', columns, sort: sort.value, rowKey: row => row.key,
  rows: ordered.value.slice((page.value - 1) * pageSize, page.value * pageSize),
}));

function changeSort(value: DataTableSort | null) {
  sort.value = value ?? defaultSort;
  page.value = 1;
}

watch(pages, value => { page.value = Math.min(page.value, value); });
watch(() => props.range, () => { page.value = 1; });
</script>

<template>
  <AcornReportCard role="region" aria-label="Model efficiency" :aria-busy="loading">
    <AcornHeading slot="heading" size="sm"><h3>Model efficiency</h3></AcornHeading>
    <AcornText slot="description" size="sm" tone="secondary"><span>LLM calls only. Input and output are token counts. Cost is in USD.</span></AcornText>
    <AcornStack v-if="rows.length">
      <AcornText v-if="incomplete" size="sm"><p>Some model usage is unavailable for this range.</p></AcornText>
      <ModelsTable data-responsive-table-policy="cachingModels" :value="table" @data-table-sort-request="changeSort($event.detail)">
        <template #cell="{ row, columnId, value }">
          <AcornModelChip v-if="columnId === 'model'" :model="row.model" :provider="row.provider" :label="row.label" presentation="inline" />
          <span v-else-if="columnId === 'cost'" data-acorn-table-numeric :title="row.exactCost === null ? undefined : `${row.exactCost} USD`">{{ costReportMoney(row.cost, row.exactCost) }}</span>
          <span v-else-if="columnId === 'hitRate'" data-acorn-table-numeric>{{ typeof value === 'number' ? `${(value * 100).toFixed(1)}%` : '—' }}</span>
          <span v-else data-acorn-table-numeric>{{ costCount(value as number | null) }}</span>
        </template>
      </ModelsTable>
      <AcornPagination v-if="pages > 1" :page="page" :page-count="pages" label="Model efficiency pages" navigation="text" size="sm" hide-summary @pagination-page-request="page = $event.detail.page" />
    </AcornStack>
    <AcornText v-else-if="incomplete" size="sm"><p>Model efficiency data is unavailable.</p></AcornText>
    <ReportEmptyState v-else :value="{ heading: 'No LLM model usage recorded for this range.', headingLevel: 4 }" />
  </AcornReportCard>
</template>

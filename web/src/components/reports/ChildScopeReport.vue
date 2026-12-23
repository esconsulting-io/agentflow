<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, useId, watch } from 'vue';
import { AcornBox, AcornButton, AcornContentSection, AcornDataTable, AcornInformationList, AcornStack } from '@es-agentflow/acorn-ui-vue';
import type { AcornDataTableInstance, ChartValue, DataTableColumn, DataTableValue } from '@es-agentflow/acorn-ui-vue';
import type { ScopeOption } from "../../lib/responses/resources/admin_scopes.ts";
import { AcornHeading, AcornText } from '../AcornTypography';
import CollectionDetailDrawer from '../CollectionDetailDrawer.vue';
import LoadingStatus from '../LoadingStatus.vue';
import ReadFailureAlert from '../ReadFailureAlert.vue';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
import ChartReportCard from './ChartReportCard.vue';
import { supportsChildScopeMetrics, type ChildScopePeriod, type ChildScopeReport, type ChildScopeReportRead } from '../../lib/child-scope-reports';
import { costRanges } from '../../lib/cost';
import { costExactMoney } from '../../lib/cost-budget';
import { usageCount, usageRanges } from '../../lib/usage';
import { usageDateLabels } from '../../lib/usage-normalization';
import { contextLabel, directScopeOptions, resolveDirectChild } from '../../lib/workspace-scope';
import type { ScopeDirectory, WorkspaceContext } from '../../lib/workspace-scope';

const props = defineProps<{
  context: WorkspaceContext;
  directory: ScopeDirectory;
  period: ChildScopePeriod;
  since: string | null;
  periodUnavailable?: boolean;
  read: ChildScopeReportRead;
}>();
const emit = defineEmits<{ 'children-change': [value: boolean] }>();
type Child = { id: string; name: string; option: ScopeOption };
type ReadState = { phase: 'loading' | 'unavailable' | 'unsupported' } | { phase: 'ready'; report: ChildScopeReport };
type ChildRow = Child & { state: ReadState | undefined };
const ChildTable = AcornDataTable as new () => AcornDataTableInstance<ChildRow>;
const headingId = useId(), drawerHeading = ref<HTMLElement | null>(null);
const children = shallowRef<Child[] | null>(null), directoryFailed = ref(false), directoryRetry = ref(0);
const pageSize = 5, page = ref(1), rowsRetry = ref(0);
const states = shallowRef(new Map<string, ReadState>());
const selected = shallowRef<{ child: Child; opener: HTMLElement } | null>(null);
const detail = shallowRef<ReadState>({ phase: 'loading' }), detailRetry = ref(0);
const cost = computed(() => props.period.kind === 'cost');
const rangeLabel = computed(() => (cost.value ? costRanges : usageRanges).find(range => range.value === props.period.range)?.label ?? '');
const hasNextLevel = computed(() => Boolean(props.context.provider.levels[props.context.path?.path.length ?? 0]));
const currentRows = computed(() => children.value?.slice((page.value - 1) * pageSize, page.value * pageSize) ?? []);
const pages = computed(() => Math.ceil((children.value?.length ?? 0) / pageSize));
const parentName = computed(() => contextLabel(props.context));
const reportTitle = computed(() => cost.value ? 'Cost by child scope' : 'Usage by child scope');
const trendLabel = computed(() => cost.value ? 'Spend' : 'Requests');
const detailReport = computed(() => detail.value.phase === 'ready' ? detail.value.report : null);
const detailMetrics = computed(() => {
  const report = detailReport.value;
  if (!report) return [];
  if (report.kind === 'usage') return [
    { label: 'Requests', value: usageCount(report.requests) },
    { label: 'Conversations', value: usageCount(report.conversations) },
    { label: 'Tokens', value: usageCount(report.tokens) },
  ];
  return [
    { label: 'Spend in range', value: costExactMoney(report.spend) },
    { label: 'Monthly budget', value: report.funding ? costExactMoney(report.funding.limit) : 'Unavailable' },
    ...(report.funding ? [
      { label: 'Funding source', value: report.funding.name },
      { label: report.funding.shared ? 'Funding source month-to-date spend' : 'Month-to-date budget use',
        value: report.funding.recorded === null ? 'Unavailable' : costExactMoney(report.funding.recorded) },
    ] : []),
  ];
});
const trend = computed<ChartValue | undefined>(() => {
  const days = detailReport.value?.trend ?? [];
  if (!days.length) return undefined;
  const labels = usageDateLabels(days);
  return {
    series: [{ id: 'daily', label: trendLabel.value }],
    data: days.map((day, index) => ({ id: day.date, label: labels[index], values: { daily: day.value } })),
  };
});

function measurement(row: ChildRow, field: string) {
  if (row.state?.phase !== 'ready') return row.state ? 'Unavailable' : '—';
  const { report } = row.state;
  if (report.kind === 'cost') {
    if (field === 'spend') return costExactMoney(report.spend);
    if (!report.funding) return 'Unavailable';
    if (field === 'budget') return costExactMoney(report.funding.limit);
    return report.funding.shared && report.funding.name !== 'Shared funding'
      ? `Shared · ${report.funding.name}` : report.funding.name;
  }
  if (field === 'requests') return usageCount(report.requests);
  return usageCount(field === 'conversations' ? report.conversations : report.tokens);
}
const columns = computed<DataTableColumn<ChildRow>[]>(() => {
  const metrics = cost.value
    ? [{ id: 'spend', label: 'Spend in range' }, { id: 'budget', label: 'Monthly budget' }, { id: 'funding', label: 'Funding source' }]
    : [{ id: 'requests', label: 'Requests' }, { id: 'conversations', label: 'Conversations' }, { id: 'tokens', label: 'Tokens' }];
  return [
    { id: 'scope', label: 'Child scope', value: row => row.name, identity: true, minWidth: '10rem' },
    ...metrics.map(({ id, label }) => ({
      id, label, value: (row: ChildRow) => measurement(row, id),
      alignment: id === 'funding' ? 'start' as const : 'end' as const,
    })),
  ];
});
const reportable = (row: Child) => supportsChildScopeMetrics(row.option.ref);
const measurementPending = computed(() => !props.periodUnavailable && currentRows.value.some(row => reportable(row) && !states.value.has(row.id)));
const measurementUnavailable = computed(() => currentRows.value.some(row => states.value.get(row.id)?.phase === 'unavailable'));
const coverageUnavailable = computed(() => currentRows.value.some(row => !reportable(row)));
const table = computed<DataTableValue<ChildRow>>(() => ({
  label: reportTitle.value, rows: currentRows.value.map(row => ({ ...row, state: states.value.get(row.id) })),
  rowKey: row => row.id, columns: columns.value,
  identitySize: 'compact', rowActivation: 'request', captionVisibility: 'visually-hidden',
  selectedKeys: selected.value ? [selected.value.child.id] : [],
}));

watch([() => props.directory, () => props.context, hasNextLevel, directoryRetry], async ([directory, context, hasLevel], _, onCleanup) => {
  const request = new AbortController();
  onCleanup(() => request.abort());
  children.value = null;
  directoryFailed.value = false;
  selected.value = null;
  page.value = 1;
  emit('children-change', false);
  if (!hasLevel) return;
  try {
    const options = await directScopeOptions(directory, context, request.signal);
    children.value = options.map(option => ({
      id: option.ref.scope_id, name: option.display_name || option.label, option,
    })).sort((a, b) => a.name.localeCompare(b.name));
    emit('children-change', children.value.some(reportable));
  } catch {
    if (!request.signal.aborted) directoryFailed.value = true;
  }
}, { immediate: true });

async function readChild(child: Child, signal: AbortSignal): Promise<ReadState> {
  if (!reportable(child)) return { phase: 'unsupported' };
  const { period, since, read, context, directory } = props;
  try {
    const resolved = await resolveDirectChild(directory, context, child.option, signal);
    const report = await read(resolved, period, signal);
    if (report.kind !== period.kind || !Number.isFinite(Date.parse(report.since)) ||
        since && Date.parse(report.since) !== Date.parse(since)) return { phase: 'unavailable' };
    return { phase: 'ready', report };
  } catch {
    return { phase: 'unavailable' };
  }
}

watch([currentRows, () => props.period.kind, () => props.period.range, () => props.since, rowsRetry], async ([rows], _, onCleanup) => {
  const request = new AbortController();
  onCleanup(() => request.abort());
  states.value = new Map(rows.filter(row => !reportable(row)).map(row => [row.id, { phase: 'unsupported' }]));
  if (!props.since) return;
  await Promise.all(rows.filter(reportable).map(async row => {
    const state = await readChild(row, request.signal);
    if (!request.signal.aborted) states.value = new Map(states.value).set(row.id, state);
  }));
});
watch([selected, () => props.period.kind, () => props.period.range, () => props.since, detailRetry], async ([entry], _, onCleanup) => {
  const request = new AbortController();
  onCleanup(() => request.abort());
  detail.value = { phase: entry && !reportable(entry.child) ? 'unsupported' : 'loading' };
  if (!entry || !reportable(entry.child) || !props.since) return;
  const state = await readChild(entry.child, request.signal);
  if (!request.signal.aborted) detail.value = state;
});

function refreshReports() {
  if (!children.value?.length) return;
  rowsRetry.value++;
  detailRetry.value++;
}
onMounted(() => window.addEventListener('focus', refreshReports));
onBeforeUnmount(() => window.removeEventListener('focus', refreshReports));

function activateRow(event: Event) {
  const { id, row } = (event as CustomEvent<{ id: string; row: HTMLElement }>).detail;
  const child = currentRows.value.find(option => option.id === id);
  const opener = row.querySelector<HTMLElement>('button[data-acorn-table-identity]');
  if (child && opener) selected.value = { child, opener };
}
</script>

<template>
  <AcornContentSection v-if="hasNextLevel && (directoryFailed || children?.length)" role="region" :aria-labelledby="headingId" layout="stacked">
    <AcornHeading slot="heading" size="lg"><h2 :id="headingId">{{ reportTitle }}</h2></AcornHeading>
    <AcornStack>
      <ReadFailureAlert v-if="directoryFailed" message="Couldn’t load child scopes." @retry="directoryRetry++" />
      <template v-else>
        <AcornText size="sm" tone="secondary"><p>{{ parentName }} · {{ rangeLabel }}</p></AcornText>
        <ChildTable :data-responsive-table-policy="cost ? 'scopeCosts' : 'scopeUsage'" :value="table" :aria-busy="measurementPending" @data-table-row-activate-request.prevent="activateRow">
          <template #cell="{ row, column, columnId, value }">
            <TableRecordIdentity v-if="columnId === 'scope'" :name="row.name" :action-label="row.name" icon="navigation.scope"
              aria-haspopup="dialog" @activate="selected = { child: row, opener: $event.currentTarget as HTMLElement }" />
            <span v-else :data-acorn-table-numeric="column.alignment === 'end' ? '' : undefined">{{ value }}</span>
          </template>
        </ChildTable>
        <AcornText v-if="periodUnavailable" size="sm" tone="secondary"><p>Child reports are unavailable until the parent report loads.</p></AcornText>
        <LoadingStatus v-else-if="measurementPending" message="Loading child reports…" />
        <ReadFailureAlert v-else-if="measurementUnavailable" message="Some child reports are unavailable for this period."
          action-label="Retry child reports" @retry="rowsRetry++" />
        <AcornText v-if="coverageUnavailable" size="sm" tone="secondary"><p>Scoped reporting is unavailable for some child workspaces.</p></AcornText>
        <AcornStack v-if="pages > 1" direction="inline" role="group" aria-label="Child scope pages">
          <AcornButton variant="secondary" size="sm"><button type="button" :disabled="page === 1" @click="page--">Previous page</button></AcornButton>
          <AcornText size="sm"><span>Page {{ page }} of {{ pages }}</span></AcornText>
          <AcornButton variant="secondary" size="sm"><button type="button" :disabled="page === pages" @click="page++">Next page</button></AcornButton>
        </AcornStack>
      </template>
    </AcornStack>
  </AcornContentSection>

  <CollectionDetailDrawer v-if="selected" :label="selected.child.name" dismiss-label="Close child scope details"
    :initial-focus="drawerHeading" :return-focus="selected.opener" @close="selected = null">
    <template #heading><AcornHeading size="sm"><h2 ref="drawerHeading" tabindex="-1" data-acorn-drawer-title>{{ selected.child.name }}</h2></AcornHeading></template>
    <AcornBox><AcornStack>
      <AcornText size="sm" tone="secondary"><p>{{ parentName }} / {{ selected.child.name }} · {{ rangeLabel }}</p></AcornText>
      <AcornText v-if="detail.phase === 'unsupported'" size="sm" tone="secondary"><p>Scoped reporting is unavailable for this child workspace.</p></AcornText>
      <AcornText v-else-if="periodUnavailable" size="sm" tone="secondary"><p>Child reports are unavailable until the parent report loads.</p></AcornText>
      <LoadingStatus v-else-if="detail.phase === 'loading'" message="Loading child report…" />
      <ReadFailureAlert v-else-if="detail.phase === 'unavailable'" message="This child report is unavailable for the selected period."
        action-label="Retry child report" @retry="detailRetry++" />
      <template v-else>
        <AcornInformationList><dl><div v-for="metric in detailMetrics" :key="metric.label"><dt>{{ metric.label }}</dt><dd>{{ metric.value }}</dd></div></dl></AcornInformationList>
        <ChartReportCard :title="cost ? 'Daily spend' : 'Requests over time'" :summary="`Daily ${trendLabel.toLowerCase()} (UTC)`"
          :value="trend" kind="bar" :number-format="cost ? { style: 'currency', currency: 'USD' } : { maximumFractionDigits: 0 }"
          :config="{ axes: 'both', grid: 'horizontal', legend: 'none' }" mode="representations"
          :empty-heading="cost ? 'No daily spend available for this range.' : 'No daily requests available for this range.'" />
      </template>
    </AcornStack></AcornBox>
  </CollectionDetailDrawer>
</template>

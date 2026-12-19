<script setup lang="ts">
import { computed } from 'vue';
import { groupChartModels, modelChartColors, modelChartLegend } from '../../lib/model-chart-colors';
import { AcornStack, type ChartConfig, type ChartValue } from '@esconsulting-io/acorn-ui-vue';
import ChartReportCard from '../reports/ChartReportCard.vue';
import UsageTable from './UsageTable.vue';
import { usageDateLabels, usageHasActivity, usageInspectionDate } from '../../lib/usage-normalization';
import { usageColumns, usageDisplayRows, type UsageTool } from '../../lib/usage-tables';
import type { UsageHost, UsageMetrics } from '../../lib/usage';

const props = defineProps<{
  metrics: UsageMetrics;
  presentation: UsageHost['presentation'];
  tools: UsageTool[];
  loading: boolean;
}>();

const chartConfig: ChartConfig = {
  xAxis: 'time',
  axes: 'both',
  axisTitles: { x: 'UTC day' },
  grid: 'horizontal',
  legend: 'none',
  legendAlign: 'start',
  curve: 'linear',
  points: true,
  strokeWidth: 2,
  dataTable: 'accessible',
  formatting: {
    coordinate: {
      labels: { kind: 'date', pattern: 'MMM d', units: { month: 'MMM yy', year: 'yyyy' }, utc: true },
      inspection: { kind: 'date', pattern: 'MMM d, yyyy', utc: true },
    },
  },
};
const entityColors = [
  'var(--acorn-chart-series-1)',
  'var(--acorn-chart-category-violet)',
  'var(--acorn-chart-category-green)',
  'var(--acorn-chart-category-orange)',
  'var(--acorn-chart-category-berry)',
];
const countFormat: Intl.NumberFormatOptions = { maximumFractionDigits: 2 };
const utcDayMs = 86_400_000;

function entityTimeline(dates: Set<string>, fillIdleDays: boolean) {
  const timeline: { date: string; x: number }[] = [];
  const add = (x: number) => timeline.push({ date: new Date(x).toISOString().slice(0, 10), x });
  for (const date of [...dates].sort()) {
    const x = Date.parse(date);
    const previous = timeline.at(-1)?.x;
    if (fillIdleDays && previous !== undefined && x - previous > utcDayMs) {
      add(previous + utcDayMs);
      if (x - previous > 2 * utcDayMs) add(x - utcDayMs);
    }
    timeline.push({ date, x });
  }
  return timeline;
}

const groups = computed(() => {
  const { metrics, presentation, tools } = props;
  const hasActivity = usageHasActivity(metrics);
  const days = new Map(metrics.by_day.map(day => [day.date, day]));
  const reports = [
    {
      id: 'model', title: 'Model requests over time', label: 'By model',
      entity: 'models',
      measure: 'requests', unit: 'Requests', total: metrics.totals.requests, rows: metrics.by_model,
      noActivity: 'No model usage yet.',
      unavailable: 'Daily request counts are unavailable.',
      empty: hasActivity ? 'Model usage is unavailable for recorded activity.' : 'No model usage yet.',
    },
    {
      id: 'sub-agent', title: 'Sub-agent calls over time', label: 'Sub-agent calls',
      entity: 'sub-agents',
      measure: 'sub_agent_calls', unit: 'Calls', total: metrics.totals.sub_agent_calls, rows: metrics.by_sub_agent,
      noActivity: 'No sub-agent calls yet.',
      unavailable: 'Daily sub-agent call counts are unavailable.',
      empty: metrics.coverage.by_sub_agent && metrics.totals.sub_agent_calls === 0
        ? 'No sub-agent calls yet.'
        : hasActivity ? 'Sub-agent detail is unavailable for recorded activity.' : 'No sub-agent calls yet.',
    },
    {
      id: 'tool', title: 'Tool calls over time', label: 'Tool calls',
      entity: 'tools',
      measure: 'tool_calls', unit: 'Calls', total: metrics.totals.tool_calls, rows: metrics.by_tool,
      noActivity: 'No tool calls yet.',
      unavailable: 'Daily tool call counts are unavailable.',
      empty: metrics.coverage.by_tool && metrics.totals.tool_calls === 0
        ? 'No tool calls yet.'
        : hasActivity ? 'Tool detail is unavailable for recorded activity.' : 'No tool calls yet.',
    },
  ] as const;

  return reports.map(report => {
    const { id, entity, measure, unit } = report;
    const rows = usageDisplayRows(report.rows, id, presentation, tools);
    const rankedLeaders = rows.flatMap(row => {
      const counts = metrics.dailyEntityCounts.get(row.key);
      return counts ? [{ row, counts }] : [];
    }).slice(0, entityColors.length);
    const modelLeaders = id === 'model' ? groupChartModels(rankedLeaders.map(({ row, counts }) => ({
      row,
      counts,
      id: row.key,
      provider: typeof row.provider === 'string' ? row.provider : null,
      model: typeof row.model === 'string' ? row.model : null,
    }))) : undefined;
    const leaders = modelLeaders ?? rankedLeaders;
    const modelColors = modelLeaders && modelChartColors(modelLeaders);
    const series = leaders.map(({ row }, index) => {
      const label = String(row.identity);
      const duplicate = leaders.some(other => other.row !== row && other.row.identity === row.identity);
      const identity = id === 'model' ? `${row.provider} / ${row.model}` : row.tool_name ?? row.sub_agent_name;
      return {
        id: row.key,
        label: duplicate ? `${label} (${identity})` : label,
        color: modelColors?.get(row.key) ?? entityColors[index],
        stroke: index % 2 === 0 ? 'solid' as const : 'dashed' as const,
      };
    });
    const dates = new Set(days.keys());
    for (const { counts } of leaders) {
      for (const date of counts.keys()) dates.add(date);
    }
    const timeline = entityTimeline(dates, leaders.length > 0);
    const labels = usageDateLabels(timeline);
    const chart: ChartValue | undefined = leaders.length || metrics.by_day.some(day => day[measure] !== null) ? {
      series: leaders.length ? series : [{ id: measure, label: unit }],
      data: timeline.map(({ date, x }, index) => ({
        id: date,
        label: labels[index],
        inspectionLabel: usageInspectionDate(date),
        x,
        values: leaders.length
          ? Object.fromEntries(leaders.map(({ row, counts }) => [row.key, counts.get(date) ?? 0]))
          : { [measure]: days.get(date)?.[measure] ?? null },
      })),
    } : undefined;

    const multipleSeries = series.length > 1;
    const legendItems = modelLeaders && modelChartLegend(modelLeaders.map((leader, index) => ({
      id: leader.id,
      label: series[index].label,
      providerGroup: leader.providerGroup,
    })), 'series');
    const title = series.length && rows.length > series.length
      ? `${unit} over time for the top ${series.length} ${entity}`
      : report.title;
    return {
      ...report,
      title,
      rows,
      columns: usageColumns(id, presentation),
      chart,
      description: series.length === 1 ? series[0].label : undefined,
      multipleSeries,
      config: {
        ...chartConfig,
        legend: multipleSeries ? 'plain' : 'none',
        legendItems,
        legendHighlight: multipleSeries,
        points: !multipleSeries || timeline.length <= 14,
        ...(!multipleSeries ? { tooltip: { snap: 'x' as const } } : {}),
        ...(chart?.data.every(day => Object.values(day.values).every(value => (value ?? 0) < 4))
          ? { valueDomain: [0, 4] as const } : {}),
      } satisfies ChartConfig,
    };
  });
});
</script>

<template>
  <AcornStack>
    <section v-for="group in groups" :key="group.id" :aria-label="group.title" :class="{ 'usage-entity-series': group.multipleSeries }">
      <ChartReportCard
        :title="group.title"
        :description="group.description"
        :value="group.chart"
        kind="line"
        :config="group.config"
        :number-format="countFormat"
        :empty-heading="group.total === 0 ? group.noActivity : group.unavailable"
        :mode="group.chart || group.rows.length ? 'disclosure' : 'none'"
      >
        <template #drilldown>
          <UsageTable
            fit-columns
            :model-rows="group.id === 'model'"
            :rows="group.rows"
            :columns="group.columns"
            :label="group.label"
            :presentation="presentation"
            :loading="loading"
            :empty-message="group.empty"
          />
        </template>
      </ChartReportCard>
    </section>
  </AcornStack>
</template>

<style scoped>
.usage-entity-series :deep(acorn-chart) {
  --acorn-chart-height: auto;
  --acorn-chart-aspect-ratio: auto;
}
</style>

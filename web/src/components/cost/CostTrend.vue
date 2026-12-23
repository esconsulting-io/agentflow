<script setup lang="ts">
import { computed, ref } from 'vue';
import { createReportDateFormatter } from '../../lib/report-formatting';
import { withModelLabels } from '../../lib/model-display';
import { groupChartModels, modelChartColors, modelChartLegend, otherModelColor } from '../../lib/model-chart-colors';
import { AcornButton, AcornChart, AcornMenu, AcornMenuItem, AcornReportCard, AcornStack } from '@es-agentflow/acorn-ui-vue';
import type { ChartConfig, ChartLegendItem, ChartValue } from '@es-agentflow/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import ReportEmptyState from '../reports/ReportEmptyState.vue';
import CostChartValues from './CostChartValues.vue';
import type { CostPresentation, CostSummary } from '../../lib/cost';
import { costReportCurrency, costReportLocale } from '../../lib/cost-report-formatting';

const props = defineProps<{ summary: CostSummary; presentation: CostPresentation; loading: boolean }>();
const chartModes = [
  { id: 'line', label: 'Line', icon: 'chip.kpi' },
  { id: 'stacked', label: 'Stacked by model', icon: 'page.analytics' },
] as const;
const mode = ref<(typeof chartModes)[number]['id']>('line');
const stacked = computed(() => props.presentation === 'package' && mode.value === 'stacked');
const hasActivity = computed(() => props.summary.totals.requests > 0 || props.summary.totals.cost_usd !== 0 || props.summary.totals.total_tokens > 0 || props.summary.by_day.length > 0);
const hasDailyValues = computed(() => props.summary.by_day.length > 0);
const hasCompleteModelDetail = computed(() => {
  const modelTotalsByDay = new Map<string, number>();
  for (const row of props.summary.by_day_model) {
    modelTotalsByDay.set(row.date, (modelTotalsByDay.get(row.date) ?? 0) + row.cost_usd);
  }
  if (!modelTotalsByDay.size) return false;
  for (const day of props.summary.by_day) {
    const modelTotal = modelTotalsByDay.get(day.date) ?? 0;
    const tolerance = Number.EPSILON * Math.max(1, Math.abs(day.cost_usd), Math.abs(modelTotal))
      * props.summary.by_day_model.length;
    if (Math.abs(day.cost_usd - modelTotal) > tolerance) return false;
    modelTotalsByDay.delete(day.date);
  }
  return modelTotalsByDay.size === 0;
});
const fallback = computed(() => stacked.value && !hasCompleteModelDetail.value);
const fallbackMessage = 'Model detail is unavailable; showing daily totals.';

function selectMode(value: string) {
  if (value === 'line' || value === 'stacked') mode.value = value;
}

const trendDateFormatter = createReportDateFormatter(costReportLocale, { timeZone: 'UTC', includeYear: false });
const trendDateWithYearFormatter = createReportDateFormatter(costReportLocale, { timeZone: 'UTC', includeYear: true });

const chartState = computed<{ value: ChartValue; legendItems?: ChartLegendItem[] }>(() => {
  const days = props.summary.by_day.map(day => ({ ...day, timestamp: Date.parse(day.date) }));
  const years = new Set(days.filter(day => Number.isFinite(day.timestamp)).map(day => new Date(day.timestamp).getUTCFullYear()));
  const dates = years.size > 1 ? trendDateWithYearFormatter : trendDateFormatter;
  const label = (day: (typeof days)[number]) => Number.isFinite(day.timestamp) ? dates.format(day.timestamp) : day.date;

  if (!stacked.value || fallback.value) {
    return { value: {
      series: [{ id: 'cost', label: 'Cost' }],
      data: days.map(day => ({ id: day.date, label: label(day), values: { cost: day.cost_usd } })),
    } };
  }

  const models = new Map<string, { id: string; provider: string; model: string; cost: number }>();
  const dailyCosts = new Map<string, Map<string, number>>();
  for (const row of props.summary.by_day_model) {
    const id = JSON.stringify([row.provider, row.model]);
    const previous = models.get(id);
    models.set(id, {
      id,
      provider: row.provider,
      model: row.model,
      cost: (previous?.cost ?? 0) + row.cost_usd,
    });
    const daily = dailyCosts.get(row.date) ?? new Map<string, number>();
    daily.set(id, (daily.get(id) ?? 0) + row.cost_usd);
    dailyCosts.set(row.date, daily);
  }
  const ranked = [...models.values()].sort((a, b) => b.cost - a.cost);
  const leaders = groupChartModels(ranked.slice(0, 5));
  const colors = modelChartColors(leaders);
  const entries = withModelLabels(leaders).map(({ id, label, providerGroup }) => ({ id, label, providerGroup }));
  const top = new Set(entries.map(model => model.id));
  const legendEntries = ranked.length > top.size ? [...entries, { id: 'other', label: 'Other' }] : entries;
  const series = legendEntries.map(({ id, label }) => ({ id, label, color: id === 'other' ? otherModelColor : colors.get(id) }));

  return {
    legendItems: modelChartLegend(legendEntries, 'series'),
    value: {
      series,
      data: days.map(day => {
        const values = Object.fromEntries(series.map(model => [model.id, 0]));
        for (const [id, amount] of dailyCosts.get(day.date) ?? []) {
          const target = top.has(id) ? id : 'other';
          values[target] = (values[target] ?? 0) + amount;
        }
        return { id: day.date, label: label(day), values };
      }),
    },
  };
});
const chart = computed(() => chartState.value.value);

const chartConfig = computed<ChartConfig>(() => ({
  stacking: stacked.value && !fallback.value ? 'normal' : 'none',
  axes: 'both',
  grid: 'horizontal',
  legend: chart.value.series.length > 1 ? 'plain' : 'none',
  legendItems: chartState.value.legendItems,
  dataTable: 'accessible',
  points: true,
  tooltip: { snap: 'x' },
}));
</script>

<template>
  <AcornReportCard variant="chart" :representations="['chart', 'table']" view-switch-size="compact" role="region" aria-label="Daily spend" :aria-busy="loading">
    <AcornHeading slot="heading" size="sm"><h3>Daily spend</h3></AcornHeading>
    <AcornMenu v-if="presentation === 'package' && hasDailyValues" slot="actions" data-report-chart-control="type" label="Daily spend chart actions" placement="bottom-end" @menu-select="selectMode($event.detail.value)">
      <AcornButton variant="secondary" size="icon-sm">
        <button type="button" aria-label="Daily spend chart actions" data-acorn-menu-trigger>
          <AppIcon name="action.more" data-acorn-button-icon="start" />
        </button>
      </AcornButton>
      <div data-acorn-menu-content hidden>
        <AcornMenuItem v-for="option in chartModes" :key="option.id" :value="option.id" role="menuitemradio" :aria-checked="mode === option.id">
          <AppIcon :name="option.icon" />
          <span data-acorn-row-copy>{{ option.label }}</span>
          <AppIcon name="status.success" data-acorn-row-check />
        </AcornMenuItem>
      </div>
    </AcornMenu>
    <ReportEmptyState v-if="!hasActivity" :value="{ heading: 'No cost recorded yet', headingLevel: 3 }" />
    <AcornText v-else-if="!hasDailyValues" size="sm" role="status"><p>Daily cost detail is incomplete.</p></AcornText>
    <AcornStack v-else>
      <AcornText v-if="fallback" size="sm" role="status"><p>{{ fallbackMessage }}</p></AcornText>
      <AcornChart
        :value="chart"
        :kind="presentation === 'scoped' || stacked ? 'bar' : 'line'"
        label="Daily cost trend"
        :config="chartConfig"
        :number-format="costReportCurrency"
        :locale="costReportLocale"
        summary="Daily LLM spend in USD"
      />
    </AcornStack>
    <AcornStack v-if="hasDailyValues" slot="drilldown">
      <AcornText v-if="fallback" size="sm" role="status"><p>{{ fallbackMessage }}</p></AcornText>
      <CostChartValues :value="chart" label="Daily spend values" row-heading="Date" />
    </AcornStack>
  </AcornReportCard>
</template>

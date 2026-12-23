<script setup lang="ts">
import { computed } from 'vue';
import { AcornChart, AcornReportCard } from '@es-agentflow/acorn-ui-vue';
import type { ChartValue } from '@es-agentflow/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import ReportEmptyState from '../reports/ReportEmptyState.vue';
import { createReportDateFormatter } from '../../lib/report-formatting';
import { costReportLocale } from '../../lib/cost-report-formatting';
import type { CostCachingTrend } from '../../lib/cost-caching';
import CostChartValues from './CostChartValues.vue';

const props = defineProps<{
  heading: string;
  description: string;
  unavailable: string;
  empty: string;
  series: ChartValue['series'];
  trend: CostCachingTrend;
  loading: boolean;
}>();

const seriesColors = ['var(--acorn-chart-category-violet)', 'var(--acorn-chart-category-amber)', 'var(--acorn-chart-category-aqua)'];

const chart = computed<ChartValue | null>(() => {
  if (props.trend.state !== 'ready') return null;
  const years = new Set(props.trend.days.map(day => day.date.slice(0, 4)));
  const format = createReportDateFormatter(costReportLocale, { timeZone: 'UTC', includeYear: years.size > 1 });
  return {
    series: props.series.map((series, index) => ({
      ...series, color: seriesColors[index],
    })),
    data: props.trend.days.map(day => ({
      id: day.date, label: format.format(Date.parse(day.date)), values: day.values,
    })),
  };
});
</script>

<template>
  <AcornReportCard variant="chart" :representations="['chart', 'table']" view-switch-size="compact" role="region" :aria-label="heading" :aria-busy="loading">
    <AcornHeading slot="heading" size="sm"><h3>{{ heading }}</h3></AcornHeading>
    <AcornText slot="description" size="sm" tone="secondary"><span>{{ description }}</span></AcornText>
    <AcornChart
      v-if="chart"
      :value="chart"
      kind="bar"
      :label="heading"
      :summary="description"
      :config="{ stacking: 'normal', axes: 'both', grid: 'horizontal', legend: 'toggle', dataTable: 'accessible' }"
      :number-format="{ maximumFractionDigits: 0 }"
      :locale="costReportLocale"
    />
    <ReportEmptyState v-else-if="trend.state === 'empty'" :value="{ heading: empty, headingLevel: 4 }" />
    <AcornText v-else size="sm"><p>{{ unavailable }}</p></AcornText>
    <CostChartValues v-if="chart" slot="drilldown" :value="chart" :label="`${heading} values`" row-heading="Date (UTC)" unit="tokens" />
  </AcornReportCard>
</template>

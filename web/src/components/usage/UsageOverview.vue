<script setup lang="ts">
import{computed}from'vue';
import{AcornStack}from'@es-agentflow/acorn-ui-vue';
import type{ChartValue}from'@es-agentflow/acorn-ui-vue';
import ChartReportCard from '../reports/ChartReportCard.vue';
import MetricCard from '../reports/MetricCard.vue';
import { usageDateLabels, usageInspectionDate } from '../../lib/usage-normalization';
import{usageCount,usageDelta,type UsageHost,type UsageMetricComparison,type UsageMetrics}from'../../lib/usage';
const props=defineProps<{metrics:UsageMetrics;comparison?:UsageMetricComparison|null;presentation:UsageHost['presentation']}>();
const chart = (id: string, label: string, read: (day: UsageMetrics['by_day'][number]) => number | null, fullInspectionDate = false): ChartValue => {
  const days = props.metrics.by_day;
  const labels = usageDateLabels(days);
  return {
    series: [{ id, label }],
    data: days.map((day, index) => ({
      id: day.date, label: labels[index], values: { [id]: read(day) },
      ...(fullInspectionDate ? { inspectionLabel: usageInspectionDate(day.date) } : {}),
    })),
  };
};
const requestTrend = computed(() => props.metrics.by_day.length
  ? chart('requests', 'Requests', day => day.requests, props.presentation !== 'scoped')
  : undefined);
const tiles = computed(() => {
  const totals = props.metrics.totals;
  return [
    { label: 'Requests', value: usageCount(totals.requests), chart: props.metrics.by_day.length ? chart('requests', 'Requests', day => day.requests) : undefined, deltaKey: 'requests_percent_change' },
    { label: 'Active users', value: usageCount(totals.active_users), chart: undefined, deltaKey: 'active_users_percent_change' },
    { label: 'Total tokens', value: usageCount(totals.total_tokens), chart: undefined, deltaKey: 'total_tokens_percent_change' },
    {
      label: 'Success rate',
      value: totals.success_rate === null ? '—' : `${totals.success_rate.toFixed(1)}%`,
      chart: undefined,
      deltaKey: 'success_rate_percentage_point_change',
    },
  ] as const;
});
</script>
<template>
  <AcornStack>
    <div class="usage-metrics" role="group" aria-label="Usage totals">
      <MetricCard v-for="tile in tiles" :key="tile.label" :label="tile.label" :value="tile.value" :tile="true" :chart="tile.chart" :chart-summary="`${tile.label} by day`" delta-description="vs prior" :delta-badge="usageDelta(comparison, tile.deltaKey)" />
    </div>
    <ChartReportCard
      title="Requests over time" summary="Daily request counts"
      :value="requestTrend" :kind="presentation === 'scoped' ? 'bar' : 'line'"
      :config="{ axes: 'both', grid: 'horizontal', legend: 'none', points: true }" :number-format="{ maximumFractionDigits: 0 }"
      :empty-heading="metrics.totals.requests ? 'Daily request data is unavailable.' : 'No usage recorded yet.'"
      mode="representations" configurable
    />
  </AcornStack>
</template>
<style scoped>
.usage-metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,12rem),1fr));gap:var(--acorn-space-md);}
</style>

<script setup lang="ts">
import{computed}from'vue';
import{AcornContentSection,AcornStack}from'@esconsulting-io/acorn-ui-vue';
import type{ChartConfig,ChartValue}from'@esconsulting-io/acorn-ui-vue';
import{AcornHeading}from'../AcornTypography';
import ChartReportCard from '../reports/ChartReportCard.vue';
import MetricCard from '../reports/MetricCard.vue';
import{usageCount,usageDelta,usageDuration,type UsageMetricComparison,type UsageMetrics,type UsageHost}from'../../lib/usage';
import{usageDateLabels,usageInspectionDate}from'../../lib/usage-normalization';
const props=defineProps<{metrics:UsageMetrics;comparison?:UsageMetricComparison|null;presentation:UsageHost['presentation']}>();
const request=computed(()=>{const t=props.metrics.totals;return[
 {label:'Avg request',value:usageDuration(t.avg_request_duration_ms),series:'avg' as const,deltaKey:'avg_request_duration_ms_percent_change' as const},
 {label:'P50 request',value:usageDuration(t.p50_request_duration_ms),series:undefined,deltaKey:'p50_request_duration_ms_percent_change' as const},
 {label:'P95 request',value:usageDuration(t.p95_request_duration_ms),series:'p95' as const,deltaKey:'p95_request_duration_ms_percent_change' as const},
 ...(props.presentation==='package'?[{label:'P95 tool',value:usageDuration(t.p95_tool_duration_ms),series:undefined,deltaKey:'p95_tool_duration_ms_percent_change' as const}]:[])
];});
const subagent=computed(()=>{const t=props.metrics.totals;return[
 {label:'Sub-agent total',value:usageDuration(t.avg_sub_agent_duration_ms),series:undefined,deltaKey:'avg_sub_agent_duration_ms_percent_change' as const},
 {label:'Reasoning',value:usageDuration(t.avg_sub_agent_reasoning_duration_ms),series:undefined,deltaKey:'avg_sub_agent_reasoning_duration_ms_percent_change' as const},
 {label:'Response',value:usageDuration(t.avg_sub_agent_response_duration_ms),series:undefined,deltaKey:'avg_sub_agent_response_duration_ms_percent_change' as const},
 {label:'Nested tools',value:usageDuration(t.avg_sub_agent_nested_tool_duration_ms),series:undefined,deltaKey:'avg_sub_agent_nested_tool_duration_ms_percent_change' as const},
 ...(props.presentation==='scoped'?[{label:'Tools/sub-agent',value:t.avg_tool_calls_per_sub_agent_call===null?'—':usageCount(t.avg_tool_calls_per_sub_agent_call),series:undefined,deltaKey:'avg_tool_calls_per_sub_agent_call_percent_change' as const}]:[])
];});
const groups=computed(()=>[{label:'Request latency',values:request.value},{label:'Sub-agent latency',values:subagent.value}]);
const hasTiming=computed(()=>props.metrics.by_day.some(day=>day.avg_request_duration_ms!==null||day.p95_request_duration_ms!==null));
const hasSeries=(series:'avg'|'p95')=>props.metrics.by_day.some(day=>day[series==='avg'?'avg_request_duration_ms':'p95_request_duration_ms']!==null);
const chart = (seriesId: 'avg' | 'p95'): ChartValue => {
  const days = props.metrics.by_day;
  const labels = usageDateLabels(days);
  const key = seriesId === 'avg' ? 'avg_request_duration_ms' : 'p95_request_duration_ms';
  return {
    series: [{ id: seriesId, label: seriesId === 'avg' ? 'Avg' : 'P95' }],
    data: days.map((day, index) => ({
      id: day.date,
      label: labels[index],
      values: { [seriesId]: day[key] },
    })),
  };
};
const tileCharts = computed(() => ({ avg: chart('avg'), p95: chart('p95') }));
const trendConfig = {
  axes: 'both',
  grid: 'horizontal',
  points: true,
  strokeWidth: 2,
  legendHighlight: true,
} satisfies ChartConfig;

const trendChart = computed<ChartValue>(() => {
  const { avg: average, p95 } = tileCharts.value;
  const lastIndex = average.data.length - 1;
  const axisTickIndices = new Set([0, Math.round(lastIndex / 2), lastIndex]);

  return {
    series: [
      { id: 'avg', label: 'Avg', color: 'var(--acorn-chart-series-1)', markerRadius: 3 },
      { id: 'p95', label: 'P95', color: 'var(--acorn-chart-category-violet)', stroke: 'dashed', markerRadius: 3 },
    ],
    data: average.data.map((point, index) => ({
      ...point,
      axisLabel: axisTickIndices.has(index) ? point.label : '',
      inspectionLabel: usageInspectionDate(point.id),
      values: { avg: point.values.avg, p95: p95.data[index].values.p95 },
    })),
  };
});
</script>
<template>
  <AcornStack>
    <section v-for="group in groups" :key="group.label" role="region" :aria-label="group.label">
      <AcornContentSection>
        <AcornHeading slot="heading" size="md"><h2>{{ group.label }}</h2></AcornHeading>
        <div class="usage-latency-metrics">
          <MetricCard v-for="metric in group.values" :key="metric.label" :label="metric.label" :value="metric.value" :tile="true" :chart="metric.series && hasSeries(metric.series) ? tileCharts[metric.series] : undefined" :chart-summary="`${metric.label} by day`" delta-description="vs prior" :delta-badge="usageDelta(comparison, metric.deltaKey)" />
        </div>
      </AcornContentSection>
    </section>
    <ChartReportCard
      title="Latency over time" description="Daily average and P95 request latency in milliseconds."
      :value="hasTiming ? trendChart : undefined" kind="line"
      :config="trendConfig" :number-format="{ maximumFractionDigits: 1 }"
      empty-heading="No latency trend yet."
      mode="disclosure"
    />
  </AcornStack>
</template>
<style scoped>
.usage-latency-metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,12rem),1fr));gap:var(--acorn-space-md);}
</style>

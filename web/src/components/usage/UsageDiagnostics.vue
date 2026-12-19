<script setup lang="ts">
import { computed } from 'vue';
import { AcornContentSection, AcornReportCard, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import type { ChartValue } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import UsageHeatmap from './UsageHeatmap.vue';
import MetricCard from '../reports/MetricCard.vue';
import ReportEmptyState from '../reports/ReportEmptyState.vue';
import { usageDateLabels } from '../../lib/usage-normalization';
import { usageCount, usageDelta, type UsageMetricComparison, type UsageMetrics, type UsageHost } from '../../lib/usage';

const props = defineProps<{ metrics: UsageMetrics; comparison?: UsageMetricComparison | null; presentation: UsageHost['presentation'] }>();
const totals = computed(() => props.metrics.totals);
const count = (value: number | null) => value === null ? '—' : usageCount(value);
const volume = computed(() => [
  { label: 'Tool calls', deltaKey: 'tool_calls_percent_change' as const, value: count(totals.value.tool_calls), series: 'tools' as const, hasTrend: props.metrics.by_day.some(day => day.tool_calls !== null) },
  { label: 'Sub-agent calls', deltaKey: 'sub_agent_calls_percent_change' as const, value: count(totals.value.sub_agent_calls), series: 'subagents' as const, hasTrend: props.metrics.by_day.some(day => day.sub_agent_calls !== null) },
  { label: 'Tools/sub-agent', deltaKey: 'avg_tool_calls_per_sub_agent_call_percent_change' as const, value: count(totals.value.avg_tool_calls_per_sub_agent_call), series: undefined, hasTrend: false },
  { label: 'Requests/user', deltaKey: 'requests_per_active_user_percent_change' as const, value: count(totals.value.requests_per_active_user), series: undefined, hasTrend: false },
]);
const noVolume = computed(() => totals.value.tool_calls === 0 && totals.value.sub_agent_calls === 0 && totals.value.avg_tool_calls_per_sub_agent_call === null && totals.value.requests_per_active_user === null);
const tokens = computed(() => [
  { label: 'Input tokens', deltaKey: 'input_tokens_percent_change' as const, value: count(totals.value.input_tokens) },
  { label: 'Output tokens', deltaKey: 'output_tokens_percent_change' as const, value: count(totals.value.output_tokens) },
  { label: 'Total tokens', deltaKey: 'total_tokens_percent_change' as const, value: count(props.presentation === 'scoped' ? totals.value.input_tokens === null || totals.value.output_tokens === null ? null : totals.value.input_tokens + totals.value.output_tokens : totals.value.total_tokens) },
]);
function trend(series: 'tools' | 'subagents'): ChartValue {
  const days = props.metrics.by_day;
  const labels = usageDateLabels(days);
  const key = series === 'tools' ? 'tool_calls' : 'sub_agent_calls';
  return {
    series: [{ id: series, label: series === 'tools' ? 'Tool calls' : 'Sub-agent calls' }],
    data: days.map((day, index) => ({ id: day.date, label: labels[index], values: { [series]: day[key] } })),
  };
}
const tileCharts = computed(() => ({ tools: trend('tools'), subagents: trend('subagents') }));
</script>

<template>
  <AcornStack>
    <section role="region" aria-label="Usage heatmap">
      <AcornReportCard variant="chart">
        <AcornHeading slot="heading" size="md"><h2>Usage heatmap (UTC)</h2></AcornHeading>
        <AcornText slot="description" size="sm" tone="secondary"><p>Reported activity by UTC day and hour. Intensity combines requests, sub-agent calls and tool calls.</p></AcornText>
        <UsageHeatmap :buckets="metrics.heatmap" />
      </AcornReportCard>
    </section>
    <section role="region" aria-label="Volume mix">
      <AcornContentSection>
        <AcornHeading slot="heading" size="md"><h2>Volume mix</h2></AcornHeading>
        <ReportEmptyState v-if="noVolume && presentation === 'scoped'" :value="{ heading: 'No volume mix yet.', headingLevel: 3 }" />
        <div v-else class="usage-diagnostic-metrics">
          <MetricCard v-for="item in volume" :key="item.label" :label="item.label" :value="item.value" :tile="true" delta-description="vs prior" :delta-badge="usageDelta(comparison, item.deltaKey)" :chart="item.hasTrend && item.series && metrics.by_day.length ? tileCharts[item.series] : undefined" :chart-summary="`${item.label} by day`" />
        </div>
      </AcornContentSection>
    </section>
    <section role="region" aria-label="Token mix">
      <AcornContentSection>
        <AcornHeading slot="heading" size="md"><h2>Token mix</h2></AcornHeading>
        <ReportEmptyState v-if="totals.input_tokens === 0 && totals.output_tokens === 0 && presentation === 'scoped'"
          :value="{ heading: 'No token usage yet.', headingLevel: 3 }" />
        <div v-else class="usage-diagnostic-metrics">
          <MetricCard v-for="item in tokens" :key="item.label" :label="item.label" :value="item.value" :tile="true" delta-description="vs prior" :delta-badge="usageDelta(comparison, item.deltaKey)" />
        </div>
      </AcornContentSection>
    </section>
  </AcornStack>
</template>

<style scoped>
.usage-diagnostic-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 12rem), 1fr)); gap: var(--acorn-space-md); }
</style>

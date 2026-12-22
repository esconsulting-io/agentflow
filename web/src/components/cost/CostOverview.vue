<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import { computed, shallowRef } from 'vue';
import { AcornButton, AcornContentSection, AcornMetricGrid, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import { costCount, costRanges, type CostHost, type CostRange, type CostSummary } from '../../lib/cost';
import { costReportMoney, costReportLocale } from '../../lib/cost-report-formatting';
import type { CostReadStatus } from '../../lib/cost-requests';
import CostMetricDetails from './CostMetricDetails.vue';
import CostTrend from './CostTrend.vue';
import MetricCard from '../reports/MetricCard.vue';
import type { ChartValue } from '@esconsulting-io/acorn-ui-vue';

const props = defineProps<{
 host: CostHost;
 range: CostRange;
 summary: CostSummary | null;
 status: CostReadStatus;
 error: string | null;
 enforcementStatus: CostReadStatus;
}>();
const emit = defineEmits<{ 'retry-summary': [] }>();

const appliedRange = computed(() => costRanges.find(range => range.value === props.summary?.range)?.label);
const pendingRange = computed(() => props.status === 'loading' && props.summary?.range !== props.range
 ? costRanges.find(range => range.value === props.range)?.label
 : undefined);
const metrics = computed(() => {
 const totals = props.summary?.totals;
 const days = props.summary?.by_day ?? [];
 const dateFormat = new Intl.DateTimeFormat(costReportLocale, { month: 'short', day: 'numeric', timeZone: 'UTC' });
 const comparison = props.summary?.comparison;
 const percentDelta = (value: number | null | undefined) => value == null ? null : `${value > 0 ? '↑' : value < 0 ? '↓' : '→'} ${Math.abs(value).toFixed(1)}% vs. previous period`;
 const trend = (id: string, label: string, read: (day: (typeof days)[number]) => number) => {
  const data = days.map(day => ({ id: day.date, label: dateFormat.format(new Date(`${day.date}T00:00:00Z`)), values: { [id]: read(day) } }));
  const chart: ChartValue | undefined = data.length ? { series: [{ id, label }], data } : undefined;
  const first = data.at(0)?.values[id], last = data.at(-1)?.values[id];
  const trendSummary = data.length < 2 || first === undefined || last === undefined ? undefined
   : last > first ? 'Higher than the first recorded day'
   : last < first ? 'Lower than the first recorded day'
   : 'Same on the first and last recorded days';
  return { chart, trendSummary };
 };
 return props.host.presentation === 'package'
  ? [
    { label: 'Total spend', value: costReportMoney(totals?.cost_usd, totals?.cost_usd_exact), ...trend('cost', 'Spend', day => day.cost_usd), delta: percentDelta(comparison?.cost_percent_change) },
    { label: 'Total tokens', value: costCount(totals?.total_tokens), ...trend('tokens', 'Tokens', day => day.input_tokens + day.output_tokens), delta: undefined },
   ]
  : [
    { label: 'Total cost', value: costReportMoney(totals?.cost_usd, totals?.cost_usd_exact), ...trend('cost', 'Cost', day => day.cost_usd), delta: percentDelta(comparison?.cost_percent_change) },
    { label: 'Requests', value: costCount(totals?.requests), ...trend('requests', 'Requests', day => day.requests), delta: percentDelta(comparison?.requests_percent_change) },
    { label: 'Input tokens', value: costCount(totals?.input_tokens), ...trend('tokens', 'Input tokens', day => day.input_tokens), delta: percentDelta(comparison?.input_tokens_percent_change) },
    { label: 'Output tokens', value: costCount(totals?.output_tokens), ...trend('tokens', 'Output tokens', day => day.output_tokens), delta: percentDelta(comparison?.output_tokens_percent_change) },
   ];
});
const details = shallowRef<{ metric: typeof metrics.value[number]; period?: string; opener: HTMLElement } | null>(null);
</script>

<template>
 <section role="region" aria-label="Recorded spending" data-composition-type="report">
  <AcornStack>
   <AcornContentSection layout="stacked" body-surface="plain">
    <AcornHeading slot="heading" size="lg"><h2>Recorded spending</h2></AcornHeading>
    <div class="cost-peer-cards">
     <section role="region" aria-label="Spend overview" :aria-busy="status === 'loading'">
      <AcornStack>
       <AcornHeading size="sm"><h3>Selected range totals</h3></AcornHeading>
       <LoadingStatus view v-if="status === 'loading' && !summary" message="Loading cost summary…" />
       <AcornText v-else-if="status === 'unavailable'" size="sm"><p>Historical cost summaries are unavailable in this workspace.</p></AcornText>
       <template v-else-if="status === 'error'">
        <AcornText size="sm" role="alert"><p>Historical cost summary unavailable. {{ error }}</p></AcornText>
        <AcornButton variant="secondary" size="sm"><button type="button" @click="emit('retry-summary')">Retry historical summary</button></AcornButton>
       </template>
       <template v-else-if="summary">
        <AcornText v-if="appliedRange && pendingRange" size="sm" tone="secondary">
         <p>Showing {{ appliedRange }} while {{ pendingRange }} loads</p>
        </AcornText>
        <AcornMetricGrid presentation="responsive">
         <MetricCard v-for="item in metrics" :key="item.label" :label="item.label" :value="item.value" :chart="item.chart" :chart-summary="`${item.label} by day`" :info="null" tile
          :action-label="`View ${item.label} details`" @inspect="opener => details = { metric: item, period: appliedRange, opener }">
          <template v-if="item.delta || item.trendSummary" #description>
           <AcornText tone="secondary"><p>{{ item.delta ?? item.trendSummary }}</p></AcornText>
          </template>
         </MetricCard>
        </AcornMetricGrid>
       </template>
       <AcornText v-if="enforcementStatus === 'unavailable'" size="sm"><p>Budget enforcement details are unavailable in this workspace.</p></AcornText>
      </AcornStack>
     </section>

    </div>
   </AcornContentSection>

   <CostTrend v-if="summary && (status === 'ready' || status === 'loading')" :summary="summary" :presentation="host.presentation" :loading="status === 'loading'"/>

   <slot name="range-reporting"/>
   <CostMetricDetails v-if="details" :label="details.metric.label" :value="details.metric.value" :period="details.period"
    :comparison="details.metric.delta ?? details.metric.trendSummary" :chart="details.metric.chart"
    :currency="details.metric.chart?.series[0]?.id === 'cost'" :return-focus="details.opener" @close="details = null" />
  </AcornStack>
 </section>
</template>

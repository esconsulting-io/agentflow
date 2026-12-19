<script setup lang="ts">
import { computed } from 'vue';
import { registerMetric } from '@esconsulting-io/acorn-ui-elements';
import { AcornBadge, AcornButton, AcornCard, AcornChart, AcornMetric, AcornMetricTile, AcornReportCard, AcornStack, AcornTooltip } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import type { BadgeElement, ChartValue } from '@esconsulting-io/acorn-ui-vue';
import AppIcon from '../AppIcon.vue';

const props = withDefaults(defineProps<{
  label: string;
  value: string;
  chart?: ChartValue;
  chartSummary?: string;
  delta?: string | null;
  info?: string | null;
  deltaBadge?: { text: string; tone: BadgeElement['tone'] } | null;
  deltaDescription?: string;
  description?: string;
  tile?: boolean;
  actionLabel?: string;
  actionOpensDialog?: boolean;
}>(), { chart: undefined, chartSummary: undefined, delta: null, info: undefined, deltaBadge: null, tile: false, actionOpensDialog: true });

const emit = defineEmits<{ inspect: [opener: HTMLElement] }>();
registerMetric();

const metricInfo: Record<string, string> = {
  Requests: 'Number of requests.',
  'Active users': 'Distinct users with activity.',
  Chats: 'Conversation count.',
  'P95 latency': '95th percentile request duration.',
  'Total tokens': 'Tokens used.',
  'Success rate': 'Share of requests completed successfully.',
  'Avg request': 'Average request duration.',
  'P50 request': 'Median request duration.',
  'P95 request': '95th percentile request duration.',
  'P95 tool': '95th percentile tool call duration.',
  'Sub-agent total': 'Average total duration of a sub-agent call.',
  Reasoning: 'Average time spent reasoning in sub-agent calls.',
  Response: 'Average time spent responding in sub-agent calls.',
  'Nested tools': 'Average time spent in nested tool calls during sub-agent calls.',
  'Tools/sub-agent': 'Average number of tool calls per sub-agent call.',
  'Tool calls': 'Number of tool calls.',
  'Sub-agent calls': 'Number of sub-agent calls.',
  'Requests/user': 'Average requests per active user.',
  'Input tokens': 'Input tokens consumed.',
  'Output tokens': 'Output tokens generated.',
  Positive: 'Share of rated responses that received a thumbs up.',
  Coverage: 'Share of assistant responses that received feedback.',
  'Thumbs up': 'Responses that received positive feedback.',
  'Thumbs down': 'Responses that received negative feedback.',
};
const infoText = () => props.info ?? metricInfo[props.label] ?? `Definition for ${props.label}.`;
const sparkline = computed(() => props.chart ? {
  label: props.chartSummary ?? `${props.label} over time`,
  value: props.chart,
} : null);
</script>

<template>
  <AcornCard v-if="tile" class="report-metric-card" body-inset="flush" role="group" :aria-label="label">
    <AcornMetricTile :sparkline="sparkline">
      <component is="acorn-metric" v-if="$slots.leading">
        <dl>
          <dt class="report-metric-label"><slot name="leading" /><span>{{ label }}</span></dt>
          <dd><span data-acorn-metric-value><bdi>{{ value }}</bdi></span></dd>
        </dl>
      </component>
      <AcornMetric v-else :label="label" :formatted-value="value" />
      <template v-if="info !== null" #info>
        <AcornTooltip>
          <AcornButton variant="ghost" size="icon-xs">
            <button type="button" data-acorn-tooltip-toggle :aria-label="`Show definition for ${label}`">
              <AppIcon name="status.info" data-acorn-button-icon="start" />
            </button>
          </AcornButton>
          <template #content><span>{{ infoText() }}</span></template>
        </AcornTooltip>
      </template>
      <template v-if="deltaBadge" #delta>
        <AcornBadge :tone="deltaBadge.tone" :aria-label="`Change from the previous period: ${deltaBadge.text.replace(/ pp$/, ' percentage points')}`">{{ deltaBadge.text }}</AcornBadge>
      </template>
      <template v-if="$slots.description || description || deltaDescription" #description>
        <slot name="description">
          <AcornText size="sm" tone="secondary" :hidden="!description && !deltaBadge"><p>{{ description ?? deltaDescription }}</p></AcornText>
        </slot>
      </template>
      <template v-if="$slots.graph" #graph><slot name="graph" /></template>
      <template v-if="actionLabel" #action>
        <button type="button" :aria-haspopup="actionOpensDialog ? 'dialog' : undefined" @click="emit('inspect', $event.currentTarget as HTMLElement)">
          {{ actionLabel }}
        </button>
      </template>
    </AcornMetricTile>
  </AcornCard>
  <AcornReportCard v-else-if="chart" class="report-metric-card" variant="chart" role="group" :aria-label="label">
    <AcornHeading slot="heading" size="sm"><h3>{{ label }} trend</h3></AcornHeading>
    <AcornStack gap="sm">
      <AcornMetric :label="label" :formatted-value="value" />
      <AcornChart
        class="report-metric-card-chart"
        :value="chart"
        kind="line"
        :label="`${label} trend`"
        :summary="chartSummary ?? `${label} over time`"
        :config="{ axes: 'none', grid: 'none', legend: 'none', points: false }"
        :number-format="{ maximumFractionDigits: 0 }"
        locale="en-US"
      />
      <AcornText v-if="delta" size="sm" tone="secondary"><p>{{ delta }}</p></AcornText>
    </AcornStack>
  </AcornReportCard>
  <AcornCard v-else class="report-metric-card" body-inset="flush" role="group" :aria-label="label">
    <AcornMetric :label="label" :formatted-value="value" />
    <AcornText v-if="delta" size="sm" tone="secondary"><p>{{ delta }}</p></AcornText>
  </AcornCard>
</template>

<style scoped>
.report-metric-label { display: flex; align-items: baseline; gap: var(--acorn-space-xs); }
.report-metric-card-chart { --acorn-chart-height: 4.5rem; --acorn-chart-aspect-ratio: auto; }
</style>

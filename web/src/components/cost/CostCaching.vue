<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { AcornBadge, AcornCard, AcornMetric, AcornStack, AcornViewResult } from '@esconsulting-io/acorn-ui-vue';
import type { ViewResultValue } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import ReportEmptyState from '../reports/ReportEmptyState.vue';
import { costRanges, type CostRange, type CostCachingReport } from '../../lib/cost';
import { cacheSeries, tokenSeries } from '../../lib/cost-caching';
import type { CostReadStatus } from '../../lib/cost-requests';
import CostCachingChart from './CostCachingChart.vue';
import CostCachingModels from './CostCachingModels.vue';

const props = defineProps<{ summary: CostCachingReport | null; range: CostRange; status: CostReadStatus; mode: 'scoped' | 'summary' | 'tenant-required' | 'not-recorded' | 'refreshing'; scopeLabel?: string }>();
const emit = defineEmits<{ retry: [] }>();

const report = ref<HTMLElement | null>(null);
const heading = ref<HTMLElement | null>(null);
watch([() => props.summary, () => props.status, () => props.mode], async () => {
  if (!report.value?.contains(document.activeElement)) return;
  await nextTick();
  if (document.activeElement === document.body) heading.value?.focus();
});

const result = computed(() => props.summary?.caching);
const loading = computed(() => props.status === 'loading' || props.status === 'idle');
const oldRange = computed(() => costRanges.find(range => range.value === props.summary?.range)?.label);
const selectedRange = computed(() => costRanges.find(range => range.value === props.range)?.label);
const coverageDateFormat = new Intl.DateTimeFormat('en-US', { dateStyle: 'medium', timeZone: 'UTC' });
const changePointsFormat = new Intl.NumberFormat('en-US', { signDisplay: 'exceptZero', minimumFractionDigits: 1, maximumFractionDigits: 1 });
const coverageStart = computed(() => {
  const coverage = props.summary?.coverage;
  if (!coverage?.limited) return null;
  return coverageDateFormat.format(Date.parse(coverage.since));
});
const comparison = computed(() => {
  const points = result.value?.changePoints;
  if (points == null) return undefined;
  return `${changePointsFormat.format(points)} pp vs. previous period`;
});
const readResult = computed<ViewResultValue>(() => {
  if (props.mode === 'tenant-required') return {
    state: 'unavailable', heading: 'Choose Tenant level to view caching',
  };
  if (props.mode === 'not-recorded') return {
    state: 'unavailable',
    heading: 'Caching data wasn’t recorded for this scope and date range.',
  };
  if (props.mode === 'refreshing') return {
    state: 'error', heading: 'Caching data is refreshing. Try again shortly.', action: { label: 'Retry caching data' }
  };
  if (props.status === 'error') return { state: 'error', heading: 'Couldn’t load caching data', action: { label: 'Retry caching data' } };
  if (!result.value) return loading.value
    ? { state: 'loading', heading: 'Loading caching data…' }
    : { state: 'unavailable', heading: 'Caching data is unavailable in this workspace.' };
  if (loading.value && props.summary?.range !== props.range) {
    return { state: 'refreshing', heading: `Showing ${oldRange.value} while ${selectedRange.value} loads.` };
  }
  return { state: 'ready' };
});
</script>

<template>
  <section ref="report" class="cost-caching" aria-labelledby="cost-caching-heading" data-composition-type="report">
    <AcornStack gap="lg">
      <AcornHeading size="lg">
        <h2 id="cost-caching-heading" ref="heading" tabindex="-1">Prompt cache efficiency<template v-if="scopeLabel"> for {{ scopeLabel }}</template></h2>
      </AcornHeading>
      <AcornViewResult :value="readResult" @view-result-action-request="emit('retry')">
        <AcornStack v-if="result" gap="lg">
          <ReportEmptyState v-if="result.empty" variant="panel" role="status"
            :value="{ heading: coverageStart ? `0 LLM requests from ${coverageStart} (UTC).` : props.summary?.coverage ? '0 LLM requests for this range.' : 'No LLM usage recorded for this range.', headingLevel: 3 }" />
          <template v-else>
            <AcornCard role="region" aria-label="Cache hit rate" :aria-busy="loading">
              <AcornStack gap="sm">
                <AcornMetric label="Cache hit rate" :formatted-value="result.hitRate === null ? '—' : `${(result.hitRate * 100).toFixed(1)}%`" />
                <AcornText size="sm" tone="secondary"><p>Share of LLM input tokens read from the prompt cache. Embeddings are excluded.</p></AcornText>
                <AcornBadge v-if="coverageStart" size="sm" tone="neutral" variant="outline" role="status">Coverage starts {{ coverageStart }} (UTC)</AcornBadge>
                <AcornText v-if="comparison" size="sm" tone="secondary"><p>{{ comparison }}</p></AcornText>
              </AcornStack>
            </AcornCard>
            <div class="cost-peer-cards">
              <CostCachingChart
                heading="Prompt caching" description="LLM input tokens by day (UTC)"
                empty="No LLM input tokens recorded for this range."
                unavailable="Daily prompt cache data is unavailable."
                :series="cacheSeries" :trend="result.cacheTrend" :loading="loading"
              />
              <CostCachingChart
                heading="Token breakdown" description="Completion excludes reasoning."
                empty="No LLM tokens recorded for this range."
                unavailable="Daily token breakdown is unavailable."
                :series="tokenSeries" :trend="result.tokenTrend" :loading="loading"
              />
            </div>
            <CostCachingModels :rows="result.models" :incomplete="result.modelsIncomplete" :range="summary?.range ?? range" :loading="loading" />
          </template>
        </AcornStack>
      </AcornViewResult>
    </AcornStack>
  </section>
</template>

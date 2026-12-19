<script setup lang="ts">
import { computed, ref } from 'vue';
import { AcornChart, AcornMetric, AcornReportCard, AcornStack, type ChartValue } from '@esconsulting-io/acorn-ui-vue';
import { AcornHeading, AcornText } from '../AcornTypography';
import CollectionDetailDrawer from '../CollectionDetailDrawer.vue';
import DrawerRegion from '../DrawerRegion.vue';
import { costReportCurrency, costReportLocale } from '../../lib/cost-report-formatting';

const props = defineProps<{
  label: string;
  value: string;
  period?: string;
  comparison?: string | null;
  chart?: ChartValue;
  currency?: boolean;
  returnFocus: HTMLElement | null;
}>();
const emit = defineEmits<{ close: [] }>();
const heading = ref<HTMLHeadingElement | null>(null);
const title = computed(() => `${props.label} details`);
</script>

<template>
  <CollectionDetailDrawer :label="title" :dismiss-label="`Close ${title}`"
    :initial-focus="heading" :return-focus="returnFocus" @close="emit('close')">
    <template #heading>
      <AcornHeading size="sm"><h2 ref="heading" data-acorn-drawer-title tabindex="-1">{{ title }}</h2></AcornHeading>
    </template>
    <DrawerRegion>
      <AcornStack>
        <AcornText v-if="period" tone="secondary"><p>{{ period }}</p></AcornText>
        <AcornMetric :label="label" :formatted-value="value" />
        <AcornText v-if="comparison" tone="secondary"><p>{{ comparison }}</p></AcornText>
        <AcornReportCard v-if="chart" variant="chart">
          <AcornHeading slot="heading" size="sm"><h3>Recorded trend</h3></AcornHeading>
          <AcornChart :value="chart" kind="line" :label="`${label} trend`"
            :config="{ axes: 'both', grid: 'horizontal', legend: 'none', points: true, dataTable: 'accessible' }"
            :number-format="currency ? costReportCurrency : { maximumFractionDigits: 0 }"
            :locale="costReportLocale" />
        </AcornReportCard>
      </AcornStack>
    </DrawerRegion>
  </CollectionDetailDrawer>
</template>

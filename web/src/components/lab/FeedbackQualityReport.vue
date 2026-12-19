<script setup lang="ts">
import { computed } from "vue";
import { AcornContentSection } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading } from "../AcornTypography";
import MetricCard from "../reports/MetricCard.vue";
import AnalyticsEmptyResult from "./AnalyticsEmptyResult.vue";
import type { FeedbackQuality } from "../../lib/topic-analytics";

const props = defineProps<{ quality?: FeedbackQuality }>();
const count = new Intl.NumberFormat("en-US").format;
const percent = new Intl.NumberFormat("en-US", { style: "percent", minimumFractionDigits: 1, maximumFractionDigits: 1 }).format;

const qualityReport = computed(() => {
  const quality = props.quality;
  if (!quality) return null;
  const { positive, negative, responses } = quality;
  const rated = positive + negative;
  if (!rated) return null;
  return [
    { label: "Positive rate", value: percent(positive / rated), info: "Share of rated assistant responses that received a thumbs-up." },
    { label: "Feedback coverage", value: percent(rated / responses), info: "Share of all assistant responses in the selected period that received a rating." },
    { label: "Thumbs up", value: count(positive) },
    { label: "Thumbs down", value: count(negative) },
  ];
});

</script>

<template>
  <section role="region" aria-labelledby="analytics-feedback-quality">
    <AcornContentSection v-if="qualityReport">
      <AcornHeading slot="heading" size="md"><h2 id="analytics-feedback-quality">Feedback quality</h2></AcornHeading>
      <div class="analytics-feedback-metrics">
        <MetricCard v-for="item in qualityReport" :key="item.label" :label="item.label" :value="item.value" :info="item.info" tile />
      </div>
    </AcornContentSection>
    <AnalyticsEmptyResult v-else :value="{ state: 'unavailable', heading: 'Feedback quality data is unavailable.' }">
      <AcornHeading size="md"><h2 id="analytics-feedback-quality">Feedback quality</h2></AcornHeading>
    </AnalyticsEmptyResult>
  </section>
</template>

<style scoped>
.analytics-feedback-metrics {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 9rem), 1fr));
  gap: var(--acorn-space-md);
}
</style>

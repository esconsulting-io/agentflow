<script setup lang="ts">
import { AcornCard, AcornStack, AcornViewResult } from "@esconsulting-io/acorn-ui-vue";
import type { ViewResultValue } from "@esconsulting-io/acorn-ui-vue";
import type { AppIconName } from "../../lib/icons";
import ReportEmptyState from "../reports/ReportEmptyState.vue";

defineProps<{ value: ViewResultValue; icon?: AppIconName }>();
</script>

<template>
  <ReportEmptyState
    v-if="value.state === 'empty' || value.state === 'no-results'"
    variant="panel"
    role="status"
    :icon="icon"
    :value="{ heading: value.heading, description: value.description, headingLevel: 2 }"
  />
  <AcornCard v-else>
    <AcornStack gap="md">
      <slot />
      <AcornViewResult :value="value" />
    </AcornStack>
  </AcornCard>
</template>

<script setup lang="ts">
import { AcornCard, AcornEmptyState, AcornStack, AcornHeading, AcornText, AcornListItem } from '@es-agentflow/acorn-ui-vue';

defineProps<{ rows: { action: string; reason: string }[] }>();
</script>

<template>
  <AcornCard>
    <AcornStack>
      <AcornHeading size="lg"><h3>Recommendations</h3></AcornHeading>
      <AcornStack v-if="rows.length" role="list">
        <AcornListItem v-for="(row, index) in rows" :key="index" role="listitem">
          <AcornText v-if="rows.length > 1" slot="leading" class="ordinal" tone="secondary" aria-hidden="true">
            <span>{{ index + 1 }}.</span>
          </AcornText>
          <AcornStack class="recommendation">
            <AcornHeading size="md"><h4>{{ row.action }}</h4></AcornHeading>
            <AcornText size="sm" tone="secondary"><p>{{ row.reason }}</p></AcornText>
          </AcornStack>
        </AcornListItem>
      </AcornStack>
      <AcornEmptyState v-else :value="{ heading: 'No recommendations yet.', headingLevel: 4 }" />
    </AcornStack>
  </AcornCard>
</template>

<style scoped>
.ordinal { min-inline-size: var(--acorn-space-md); }
.recommendation { --acorn-stack-gap: var(--acorn-space-xs); }
</style>

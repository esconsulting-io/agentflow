<script setup lang="ts">
import { computed } from "vue";
import { AcornBox, AcornContentSection, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from "../AcornTypography";
const props = withDefaults(defineProps<{
  title: string;
  headingId?: string;
  headingTabIndex?: number;
  descriptionId?: string;
  description?: string;
  variant?: "form" | "card";
  layout?: "split" | "stacked";
  headingLevel?: 2 | 3 | 4;
  headingSize?: "lg" | "xl";
}>(), { variant: "card", layout: "stacked", headingLevel: 2 });
const headingTag = computed(() => `h${props.headingLevel}`);
</script>
<template>
  <section class="settings-section" :role="headingId ? undefined : 'region'" :aria-label="headingId ? undefined : title">
    <AcornContentSection :class="{ 'settings-card settings-field-layout': variant === 'card' }" :layout="layout" :body-surface="variant === 'form' ? 'plain' : 'framed'">
      <AcornHeading slot="heading" :size="headingSize ?? 'lg'"><component :is="headingTag" :id="headingId" :tabindex="headingTabIndex">{{ title }}</component></AcornHeading>
      <AcornText v-if="variant === 'form' && description" slot="description" size="sm" tone="secondary"><p :id="descriptionId">{{ description }}</p></AcornText>
      <AcornBox v-if="variant === 'card'">
        <div data-acorn-settings-card>
          <div v-if="$slots.actions"><slot name="actions" /></div>
          <slot />
          <div v-if="$slots['trailing-actions']" class="settings-trailing-actions" data-acorn-settings-action-row>
            <slot name="trailing-actions" />
          </div>
        </div>
      </AcornBox>
      <AcornStack v-else>
        <div v-if="$slots.actions"><slot name="actions" /></div>
        <slot />
        <AcornStack v-if="$slots['trailing-actions']" direction="inline">
          <slot name="trailing-actions" />
        </AcornStack>
      </AcornStack>
    </AcornContentSection>
  </section>
</template>
<style scoped>
.settings-section { min-inline-size: 0; }
.settings-trailing-actions { margin-block-start: var(--acorn-space-md); }
.settings-card > [slot="heading"] {
  padding-inline: var(--acorn-space-md);
  padding-block-end: var(--acorn-space-sm);
}
</style>

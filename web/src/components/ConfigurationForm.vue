<script setup lang="ts">
import LoadingStatus from "./LoadingStatus.vue";
import { AcornBadge, AcornForm, AcornInlineAlert, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { AcornText } from './AcornTypography';

defineProps<{
  label: string;
  scope?: string;
  autocomplete?: 'on' | 'off';
  status?: string;
  loading?: string;
  error?: string;
}>();
</script>

<template>
  <AcornForm layout="horizontal" control-size="md">
    <form data-acorn-settings-widths :aria-label="label" :autocomplete="autocomplete" @submit.prevent>
      <AcornStack>
        <slot name="heading" />
        <div v-if="scope"><AcornBadge size="sm">{{ scope }}</AcornBadge></div>
        <slot />
        <LoadingStatus v-if="loading" :message="loading" />
        <AcornText v-else-if="status" size="sm" tone="secondary" role="status"><p>{{ status }}</p></AcornText>
        <AcornInlineAlert v-if="error" tone="critical" announcement="assertive">
          <div data-acorn-inline-alert-message>{{ error }}</div>
          <div v-if="$slots.recovery" data-acorn-inline-alert-actions><slot name="recovery" /></div>
        </AcornInlineAlert>
        <slot name="comparison" />
        <slot name="actions" />
      </AcornStack>
    </form>
  </AcornForm>
</template>

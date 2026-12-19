<script setup lang="ts">
import { AcornLoadingIndicator, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { AcornText } from '../AcornTypography';
import type { IntegrationEditorView } from '../../composables/useIntegrationSettings';
import IntegrationTestRecovery from './IntegrationTestRecovery.vue';

defineProps<{ view: IntegrationEditorView; editable: boolean; available: boolean; descriptionId: string }>();
defineEmits<{ review: [reviewed: boolean]; resolve: [] }>();
</script>

<template>
  <AcornStack>
    <template v-if="view.busy">
      <AcornLoadingIndicator aria-hidden="true" />
      <AcornText size="sm" role="status"><p>{{ view.busy === 'test' ? 'Testing connection…' : view.busy === 'refresh' ? 'Checking saved integration…' : 'Saving integration…' }}</p></AcornText>
    </template>
    <template v-else>
      <AcornText v-if="view.error" size="sm" role="alert"><p>{{ view.error }}</p></AcornText>
      <AcornText v-if="view.testResult && (view.testResult.ok || !view.error)"
        size="sm" :role="view.testResult.ok ? 'status' : 'alert'"><p>{{ view.testResult.message }}</p></AcornText>
    </template>
    <IntegrationTestRecovery v-if="view.testUnknown && view.testRequest" :request="view.testRequest"
      :reviewed="view.testReviewed" :busy="Boolean(view.busy)" :pending-save="Boolean(view.journal) || view.credentialPending"
      :editable="editable" :available="available" :description-id="descriptionId"
      @reviewed="$emit('review', $event)" @resolve="$emit('resolve')" />
    <slot />
  </AcornStack>
</template>

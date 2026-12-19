<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { AcornButton, AcornForm, AcornInlineAlert, AcornLoadingIndicator, AcornStack } from '@esconsulting-io/acorn-ui-vue';
import { AcornText } from '../AcornTypography';
import SettingsSection from '../settings/SettingsSection.vue';
import type { ModelEmbeddingView } from '../../lib/model-access-embedding';
import ModelPickerField from '../ModelPickerField.vue';

const props = defineProps<{ state: ModelEmbeddingView }>();
const emit = defineEmits<{ choose: [id: string]; reconcile: [] }>();
const formElement = ref<HTMLFormElement | null>(null);
const reconcileButton = ref<HTMLButtonElement | null>(null);
const choices = computed(() => props.state.choices.map(model => ({
  value: model.id,
  model: model.id,
  label: model.label,
  provider: model.provider,
  group: model.group ? { id: model.provider, label: model.group } : undefined,
})));
const selection = computed(() => ({
  model: props.state.selected || undefined,
  label: props.state.label,
  provider: choices.value.find(model => model.value === props.state.selected)?.provider,
}));
watch(() => props.state.uncertain, uncertain => {
  if (!uncertain && document.activeElement === reconcileButton.value) formElement.value?.focus({ preventScroll: true });
});

defineExpose({ formElement });
</script>

<template>
  <SettingsSection id="settings-embedding" title="Knowledge base embedding" variant="card" :heading-level="3" aria-label="Embedding settings">
    <AcornForm layout="horizontal" control-size="md" class="settings-field-layout">
      <form data-acorn-settings-widths ref="formElement" tabindex="-1" aria-label="Knowledge base embedding" @submit.prevent>
        <AcornStack>
          <ModelPickerField
            label="Embedding model" trigger-label="Choose embedding model" search-label="Search embedding models"
            help-text="This model helps people in your organization find relevant knowledge base content, even when their searches use different words."
            search-by="label" size="lg" empty-message="No models found" omit-selection-description
            :model-value="state.selected" :selection="selection" :choices="choices"
            :disabled="!state.canEdit || !state.choices.length"
            :error-message="state.available && state.choices.length && state.invalid ? 'Selected embedding model is unavailable. Choose an available embedding model before saving.' : undefined"
            @update:model-value="emit('choose', $event)"
          />
          <AcornInlineAlert v-if="!state.available || !state.choices.length" tone="warning" announcement="polite">
            <div data-acorn-inline-alert-message><AcornText size="sm">
              <p>{{ !state.available ? 'Embedding changes are unavailable in this workspace.' : 'No supported embedding models available.' }}</p>
            </AcornText></div>
          </AcornInlineAlert>
          <AcornInlineAlert v-if="state.error || state.uncertain" :tone="state.uncertain ? 'warning' : 'critical'" announcement="assertive">
            <div data-acorn-inline-alert-message><AcornText size="sm"><p>{{ state.error || 'Check which embedding model was saved.' }}</p></AcornText></div>
            <div v-if="state.uncertain" data-acorn-inline-alert-actions>
              <AcornButton variant="secondary" size="sm">
                <button ref="reconcileButton" type="button" :aria-disabled="state.busy ? 'true' : undefined" @click="!state.busy && emit('reconcile')">Check saved embedding</button>
              </AcornButton>
            </div>
          </AcornInlineAlert>
          <template v-if="state.busy">
            <AcornLoadingIndicator aria-hidden="true" />
            <AcornText size="sm" role="status"><p>Saving embedding model…</p></AcornText>
          </template>
          <span v-else-if="state.status" class="sr-only" role="status" aria-atomic="true">{{ state.status }}</span>
        </AcornStack>
      </form>
    </AcornForm>
  </SettingsSection>
</template>

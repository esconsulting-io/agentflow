<script setup lang="ts">
import { computed, ref, useId, watch } from 'vue';
import { AcornButton, AcornForm, AcornFormField, AcornInlineAlert, AcornSelect, AcornStack } from '@es-agentflow/acorn-ui-vue';
import type { SelectChangeRequestDetail, SelectElement } from '@es-agentflow/acorn-ui-vue';
import { AcornText } from '../AcornTypography';
import SettingsSection from '../settings/SettingsSection.vue';
import LoadingStatus from '../LoadingStatus.vue';
import type { ModelSourceMode } from '../../lib/model-access-source';

const props = defineProps<{
  mode: ModelSourceMode;
  canManage: boolean;
  dirty: boolean;
  busy: boolean;
  saving: boolean;
  uncertain: boolean;
  readiness: string[];
  error: string | null;
  status: string | null;
  available: boolean;
  requestMode: (mode: ModelSourceMode) => boolean;
}>();
const emit = defineEmits<{ clear: []; reconcile: [] }>();
const restrictionId = useId();
const formElement = ref<HTMLFormElement | null>(null);
const reconcileButton = ref<HTMLButtonElement | null>(null);
const canEdit = computed(() => props.canManage && props.available && !props.busy && !props.uncertain);
const restriction = computed(() => {
  if (!props.canManage) return 'Contact an admin to manage organization model providers.';
  return props.available ? '' : 'Source updates are unavailable in this workspace.';
});
const choices = [
  { value: 'platform', label: 'Platform keys' },
  { value: 'byo', label: 'Bring your own keys' },
] as const;

function select(event: CustomEvent<SelectChangeRequestDetail>) {
  const { value } = event.detail;
  if (canEdit.value && (value === 'platform' || value === 'byo') && props.requestMode(value)) {
    (event.currentTarget as SelectElement).value = value;
  } else event.preventDefault();
}

function clearOnEscape(event: KeyboardEvent) {
  const target = event.target;
  if (event.defaultPrevented || target instanceof Element && target.closest('[data-acorn-select-popup]')) return;
  if (!props.dirty || props.busy || props.uncertain) return;
  event.preventDefault();
  emit('clear');
}

watch(() => props.uncertain, uncertain => {
  if (!uncertain && document.activeElement === reconcileButton.value) formElement.value?.focus({ preventScroll: true });
});

defineExpose({ formElement });
</script>

<template>
  <SettingsSection id="settings-source" title="Model source" variant="card" :heading-level="3" aria-label="Model source settings">
    <AcornForm layout="horizontal" control-size="md" class="settings-field-layout">
      <form data-acorn-settings-widths ref="formElement" tabindex="-1" aria-label="Model credential source" @submit.prevent @keydown.esc="clearOnEscape">
        <AcornStack>
          <AcornFormField label="Key mode"
            help-text="Choose which provider keys your organization uses. With your own keys, you can track usage in each provider’s dashboard.">
            <AcornSelect :value="mode" controlled @select-change-request="select">
              <select data-acorn-select-control name="model-source" :disabled="!canEdit" :aria-describedby="restriction ? restrictionId : undefined">
                <option v-for="choice in choices" :key="choice.value" :value="choice.value">{{ choice.label }}</option>
              </select>
            </AcornSelect>
          </AcornFormField>
          <AcornText v-if="restriction" size="sm"><p :id="restrictionId">{{ restriction }}</p></AcornText>
          <AcornInlineAlert v-if="mode === 'byo' && readiness.length" tone="warning" announcement="polite">
            <div data-acorn-inline-alert-message><AcornText size="sm"><p>{{ readiness.join(' ') }}</p></AcornText></div>
          </AcornInlineAlert>
          <AcornInlineAlert v-if="error || uncertain" tone="warning" announcement="assertive">
            <div data-acorn-inline-alert-message><AcornText size="sm"><p>{{ error || 'Check which model source was saved.' }}</p></AcornText></div>
            <div v-if="uncertain" data-acorn-inline-alert-actions>
              <AcornButton variant="secondary" size="sm">
                <button ref="reconcileButton" type="button" :aria-disabled="busy ? 'true' : undefined" @click="!busy && emit('reconcile')">Check saved state</button>
              </AcornButton>
            </div>
          </AcornInlineAlert>
          <LoadingStatus v-if="saving" message="Saving source…" />
          <span v-else-if="status" class="sr-only" role="status" aria-atomic="true">{{ status }}</span>
        </AcornStack>
      </form>
    </AcornForm>
  </SettingsSection>
</template>

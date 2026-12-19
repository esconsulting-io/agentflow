<script setup lang="ts">
import { computed } from 'vue';
import { AcornForm, AcornInformationList } from '@esconsulting-io/acorn-ui-vue';
import { AcornText } from '../AcornTypography';
import AppIcon from '../AppIcon.vue';
import ItemDetailLayout from '../item-detail/ItemDetailLayout.vue';
import ItemDetailInformation from '../item-detail/ItemDetailInformation.vue';
import SettingsSection from '../settings/SettingsSection.vue';
import GuardrailConfiguration from './GuardrailConfiguration.vue';
import type { GuardrailDraft } from '../../lib/guardrail-drafts';
import { guardrailDraft } from '../../lib/guardrail-drafts';
import { guardrailSchemaUnsupported } from '../../lib/guardrail-validation';
import type { GuardrailModel, GuardrailRecord } from '../../lib/guardrails';

const props = defineProps<{
  record: GuardrailRecord;
  models?: GuardrailModel[];
  revision?: number;
  catalogDraft?: GuardrailDraft;
  disabled?: boolean;
}>();

const rows = computed(() => [
  { key: 'stage', label: 'Applies to', value: props.record.stage === 'prompt' ? 'Prompt' : 'Response' },
  { key: 'execution', label: 'Execution mode', value: props.record.execution_mode === 'blocking' ? 'Blocking' : 'Background' },
  { key: 'evaluator', label: 'Evaluator', value: props.record.evaluator_type === 'llm' ? 'LLM' : 'Deterministic' },
]);
const draft = computed(() => props.catalogDraft ?? guardrailDraft(props.record));
const unsupported = computed(() => guardrailSchemaUnsupported(props.record));
</script>

<template>
  <ItemDetailLayout :description="record.description" data-resource-detail="guardrails">
    <template #notice><slot name="notice" /></template>
    <template #information><ItemDetailInformation :rows="rows" flush /></template>
    <template #sections>
      <SettingsSection title="Configuration" variant="form" :heading-level="3">
        <template v-if="unsupported">
          <AcornText size="sm"><p>This guardrail uses an unsupported configuration schema.</p></AcornText>
          <AcornInformationList separators="none" value-width="full">
            <dl>
              <div v-for="(value, key) in record.config" :key="key">
                <dt><span class="information-term"><AppIcon name="area.configuration" />{{ (record.config_schema.properties as Record<string, { title?: string }>)[key]?.title ?? key }}</span></dt>
                <dd>{{ typeof value === 'object' ? JSON.stringify(value) : String(value) }}</dd>
              </div>
            </dl>
          </AcornInformationList>
        </template>
        <AcornForm v-else layout="horizontal" control-size="md" class="settings-field-layout">
          <form @submit.prevent>
            <GuardrailConfiguration :key="record.id" :record="record" :draft="draft" :revision="revision ?? 0"
              :editing="false" :disabled="Boolean(disabled)" :models="models ?? []" />
          </form>
        </AcornForm>
        <slot name="configuration-status" />
      </SettingsSection>
    </template>
  </ItemDetailLayout>
</template>

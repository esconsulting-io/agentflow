<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { AcornButton, AcornForm, AcornInlineAlert, AcornLoadingIndicator, AcornStack } from '@es-agentflow/acorn-ui-vue';
import { AcornText } from '../AcornTypography';
import SettingsSection from '../settings/SettingsSection.vue';
import type { ModelEmbeddingView } from '../../lib/model-access-embedding';
import type {ModelAccessRepository} from '../../lib/model-access-repository';
import {visionOptions,type PdfVision} from '../../lib/pdf-vision';
import {AcornSelect, AcornFormField} from '@es-agentflow/acorn-ui-vue';
import ModelPickerField from '../ModelPickerField.vue';

const props = defineProps<{ state: ModelEmbeddingView; repository: ModelAccessRepository; revision: object }>();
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

const vision=ref<PdfVision|null>(null);
const saving=ref(false);
const message=ref('');
let request:AbortController;
watch(()=>[props.repository,props.revision] as const,async ([repository],_,cleanup)=>{
 const controller=request=new AbortController();
 cleanup(()=>controller.abort());
 vision.value=null;
 message.value='';
 saving.value=false;
 if(!repository.readVision)return;
 try{
  const value=await repository.readVision(controller.signal);
  if(!controller.signal.aborted)vision.value=value;
 }catch{if(!controller.signal.aborted)message.value='Could not load PDF vision settings. Refresh to retry.';}
},{immediate:true});
async function chooseVision(event:Event){
 const select=event.target as HTMLSelectElement;
 const model=select.value;
 const {signal}=request;
 if(!vision.value||saving.value||!props.repository.saveVision)return;
 saving.value=true;
 message.value='';
 try{
  await props.repository.saveVision(model,signal);
  if(!signal.aborted){
   vision.value.model=model;
   message.value='PDF vision model saved.';
  }
 }catch{
  if(!signal.aborted){
   select.value=vision.value.model;
   message.value='Could not confirm PDF vision settings. Refresh before retrying.';
  }
 }finally{if(!signal.aborted)saving.value=false;}
}
defineExpose({ formElement });
</script>

<template>
  <SettingsSection id="settings-embedding" title="Knowledge base models" variant="card" :heading-level="3" aria-label="Embedding settings">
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
          <AcornFormField v-if="vision" label="PDF vision model" help-text="Used when someone turns on “Read images in PDFs” for a new knowledge base. Changes save immediately.">
            <AcornSelect :value="vision.model">
              <select data-acorn-select-control :disabled="saving || !state.canEdit || !repository.saveVision" @change="chooseVision">
                <option v-for="option in visionOptions(vision)" :key="option.value" :value="option.value">{{ option.label }}</option>
              </select>
            </AcornSelect>
          </AcornFormField>
          <AcornText v-if="message" role="status" size="sm"><p>{{ message }}</p></AcornText>
        </AcornStack>
      </form>
    </AcornForm>
  </SettingsSection>
</template>

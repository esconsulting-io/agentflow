<script setup lang="ts">
import {computed,ref,shallowRef,watch} from 'vue';
import {AcornButton,AcornConfigurationForm,AcornModelChip,AcornStack} from '@es-agentflow/acorn-ui-vue';
import type {ConfigurationChangeDetail} from '@es-agentflow/acorn-ui-vue';
import {AcornText} from '../AcornTypography';
import ModelPickerField from '../ModelPickerField.vue';
import ItemDetailInformation from '../item-detail/ItemDetailInformation.vue';
import {formatModelName,type ModelChoice} from '../../lib/model-display';
import {guardrailFormConfiguration,guardrailFormDraft} from '../../lib/guardrail-validation';
import {withRequiredLabels} from '../../lib/required-label';
import type {GuardrailDraft} from '../../lib/guardrail-drafts';
import type {GuardrailRecord,GuardrailModel} from '../../lib/guardrails';
const props=defineProps<{record:GuardrailRecord;draft:GuardrailDraft;editing:boolean;disabled:boolean;models:GuardrailModel[];revision:number;errors?:Record<string,string>;creating?:boolean}>();
const emit=defineEmits<{change:[draft:GuardrailDraft]}>();
function createBaseForm(){
 const configuration=guardrailFormConfiguration(props.record,props.draft);
 if(!props.creating)return configuration;
 return{...configuration,fields:configuration.fields.filter(field=>field.key!=='cadence'),
  values:Object.fromEntries(Object.entries(configuration.values).filter(([key])=>key!=='cadence')),
  defaults:Object.fromEntries(Object.entries(configuration.defaults).filter(([key])=>key!=='cadence'))};
}
function createForm(){
 const configuration=createBaseForm();
 return props.editing?withRequiredLabels(configuration,props.record.evaluator_type==='llm'?['policy','replacement_message']:['replacement_message']):configuration;
}
const form=shallowRef(createForm());
const formErrors=computed(()=>Object.fromEntries(Object.entries(props.errors??{}).filter(([key])=>form.value.fields.some(field=>field.key===key))));
watch(()=>props.revision,()=>{form.value=createForm();});
function change(detail:ConfigurationChangeDetail){const values:Record<string,string|boolean>={};for(const[key,value]of Object.entries(detail.values))if(typeof value==='string'||typeof value==='boolean')values[key]=value;const next=guardrailFormDraft(props.record,props.draft,values);if(props.creating)next.cadence=props.draft.cadence;emit('change',next);}
const modelsById = computed(() => new Map(props.models.map(model => [model.id, model])));
const options = computed<readonly ModelChoice[]>(() => {
 return [...new Set(props.record.allowed_models.filter(id => id.trim()))].map(id => {
  const model = modelsById.value.get(id);
  const provider = model?.provider.trim();
  const group = provider || id.split('/')[0] || 'Other';
  return {
   value: id,
   model: id,
   label: model?.label || id,
   group: { id: group, label: group },
   ...(provider ? { provider } : {}),
   ...(model?.disabled ? { disabled: true, disabledReason: model.disabledReason ?? 'Model is unavailable.' } : {}),
  };
 });
});
const modelId = computed(() => props.draft.model.trim() ? props.draft.model : '');
const selectedModel = computed(() => modelsById.value.get(modelId.value));
const selectedLabel = computed(() => formatModelName(modelId.value, selectedModel.value?.label));
const pickerSelection = computed(() => ({
 model: modelId.value || undefined,
 label: modelId.value ? selectedModel.value?.label || modelId.value : 'Choose model',
 provider: selectedModel.value?.provider,
}));
const copyStatus = ref('');
let copyRequest = 0;
watch(modelId, () => { copyRequest++; copyStatus.value = ''; }, { flush: 'sync' });
async function copyModelId() {
 const value = modelId.value;
 if (!value) return;
 const request = ++copyRequest;
 copyStatus.value = '';
 try {
  await navigator.clipboard.writeText(value);
  if (request === copyRequest) copyStatus.value = 'Model ID copied.';
 } catch {
  if (request === copyRequest) copyStatus.value = 'Couldn’t copy model ID.';
 }
}
</script>
<template>
  <AcornStack>
    <component :is="editing ? 'div' : AcornStack" :data-acorn-settings-rows="editing ? '' : undefined">
      <fieldset class="guardrail-fields" :disabled="disabled">
        <legend class="sr-only">Guardrail configuration</legend>
        <AcornConfigurationForm :configuration="form" :mode="editing ? 'edit' : 'display'" :field-errors="formErrors"
          @configuration-change="change" />
      </fieldset>
      <template v-if="record.evaluator_type === 'llm'">
        <ModelPickerField v-if="editing" label="Model" required search-label="Search models"
          :choices="options" :model-value="modelId" :selection="pickerSelection" :error-message="errors?.model"
          :omit-selection-description="!modelId" :disabled="disabled || !options.length" layout="horizontal" size="md"
          @update:model-value="model => emit('change', { ...draft, model })" />
        <ItemDetailInformation v-else :rows="[{ key: 'model', label: 'Model', value: '' }]" flush>
          <template #value-model>
            <AcornModelChip v-if="modelId" :model="modelId" :label="selectedLabel" :provider="selectedModel?.provider" overflow="wrap" />
            <AcornText v-else size="sm"><p>—</p></AcornText>
          </template>
        </ItemDetailInformation>
      </template>
      <slot name="trailing-fields" />
    </component>
    <div v-if="!creating && record.evaluator_type === 'llm' && modelId" class="guardrail-model-identity" role="group"
      aria-labelledby="guardrail-model-id-label">
      <AcornText size="sm"><p id="guardrail-model-id-label">Model ID</p></AcornText>
      <div class="guardrail-model-copy">
        <AcornText size="sm"><p class="guardrail-model-id"><bdi>{{ modelId }}</bdi></p></AcornText>
        <AcornButton variant="ghost" size="sm"><button type="button" @click="copyModelId">Copy model ID</button></AcornButton>
        <AcornText size="sm" role="status"><span>{{ copyStatus }}</span></AcornText>
      </div>
    </div>
  </AcornStack>
</template>
<style scoped>
.guardrail-fields{border:0;margin:0;padding:0;min-inline-size:0}
.guardrail-model-identity{display:grid;grid-template-columns:var(--app-settings-field-columns);align-items:start;column-gap:var(--acorn-space-md);min-inline-size:0}
.guardrail-model-id{overflow-wrap:anywhere;user-select:text}
.guardrail-model-copy{display:flex;align-items:center;flex-wrap:wrap;gap:var(--acorn-space-sm);min-inline-size:0}
</style>

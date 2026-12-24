<script setup lang="ts">
import {computed,reactive,ref,useId,watch} from 'vue';
import {AcornButton,AcornConfirmationDialog,AcornForm,AcornFormField,AcornInlineAlert,AcornInput,AcornLoadingIndicator,AcornSelect,AcornStack,AcornText} from '@es-agentflow/acorn-ui-vue';
import type {SelectChangeRequestDetail} from '@es-agentflow/acorn-ui-vue';
import CreateDrawer from '../CreateDrawer.vue';
import SettingsSection from '../settings/SettingsSection.vue';
import GuardrailConfiguration from './GuardrailConfiguration.vue';
import type {GuardrailsController} from '../../composables/useGuardrailsWorkspace';
import type { GuardrailCreateRequest } from '@es-agentflow/sdk';
import type {GuardrailRecord} from '../../lib/guardrails';
import type {GuardrailDraft} from '../../lib/guardrail-drafts';
import {showsGuardrailFailure} from '../../lib/guardrail-validation';

const props=defineProps<{controller:GuardrailsController}>();
const id=useId(),drawer=ref<InstanceType<typeof CreateDrawer>|null>(null),discardOpen=ref(false),discardReturn=ref<HTMLElement|null>(null);
const name=ref(''),description=ref(''),stage=ref<'prompt'|'response'>('prompt'),executionMode=ref<'background'|'blocking'>('background');
const defaultFailureMessage = 'This message did not satisfy the configured guardrail.';
const draft=ref<GuardrailDraft>({cadence:'every_turn',config:{},model:'',policy:'',replacement_message:defaultFailureMessage});
const checkEvery=ref(1),onViolation=ref<'correct'|'replace'>('correct'),revision=ref(0);
watch([stage, executionMode], () => { revision.value++; });
const stageOptions = [
 {value:'prompt',label:'Prompt'},
 {value:'response',label:'Response'},
] as const;
const executionOptions = [
 {value:'background',label:'Background'},
 {value:'blocking',label:'Blocking'},
] as const;
const cadenceOptions = [
 {value:'every_turn',label:'Every turn'},
 {value:'first_message',label:'First message'},
] as const;
const violationOptions = [
 {value:'correct',label:'Correct the response'},
 {value:'replace',label:'Replace the answer with the failure message'},
] as const;

function selectValue<T extends string>(event: CustomEvent<SelectChangeRequestDetail>, options: readonly {value:T}[], update: (value:T) => void) {
 const choice = options.find(option => option.value === event.detail.value);
 if(choice) update(choice.value);
}

const touched=reactive({name:false,interval:false,model:false,policy:false,replacement:false});
const modelIds=computed(()=>props.controller.createModels.map(model=>model.id));
const record=computed(()=>({id:'new-guardrail',label:name.value||'New guardrail',name:name.value||'New guardrail',description:description.value,stage:stage.value,execution_mode:executionMode.value,evaluator_type:'llm',source:'custom',available:true,enabled:true,editable:true,can_delete:false,default_for_new_agent:false,agents:[],created_at:null,updated_at:null,customized:false,policy:draft.value.policy,default_policy:null,replacement_message:draft.value.replacement_message,default_replacement_message:'',model:draft.value.model||null,default_model:null,config:draft.value.config,default_config:{},config_schema:{type:'object',properties:{},required:[]},cadence:draft.value.cadence,check_every_n_messages:checkEvery.value,on_violation:onViolation.value,available_models:modelIds.value,allowed_models:modelIds.value,is_custom:true} as unknown as GuardrailRecord));
const nameError=computed(()=>touched.name&&!name.value.trim()?'Name is required.':'');
const intervalInvalid=computed(()=>!Number.isInteger(checkEvery.value)||checkEvery.value<1||checkEvery.value>10000);
const intervalError=computed(()=>touched.interval&&intervalInvalid.value?'Enter a whole number from 1 to 10,000.':'');
const configurationErrors=computed(()=>({model:touched.model&&!draft.value.model.trim()?'Choose an available model.':'',policy:touched.policy&&!draft.value.policy.trim()?'Policy is required.':'',replacement_message:touched.replacement&&!draft.value.replacement_message.trim()?'Blocked response is required.':''}));
const requiresFailureMessage = computed(() => showsGuardrailFailure(record.value));
const valid=computed(()=>Boolean(name.value.trim())&&!intervalInvalid.value&&Boolean(draft.value.model.trim())&&Boolean(draft.value.policy.trim())&&(!requiresFailureMessage.value||Boolean(draft.value.replacement_message.trim()))&&!props.controller.createModelsLoading&&modelIds.value.length>0);
const dirty=computed(()=>Boolean(name.value.trim()||description.value.trim()||stage.value!=='prompt'||executionMode.value!=='background'||draft.value.model||draft.value.policy||draft.value.replacement_message!==defaultFailureMessage||draft.value.cadence!=='every_turn'||checkEvery.value!==1||onViolation.value!=='correct'));
function submit() {
 touched.name = true;
 touched.interval = true;
 touched.model = true;
 touched.policy = true;
 touched.replacement = true;
 if (!valid.value || props.controller.createBusy) return;
 const request: GuardrailCreateRequest = {
  name: name.value.trim(),
  description: description.value.trim(),
  stage: stage.value,
  execution_mode: executionMode.value,
  policy: draft.value.policy,
  model: draft.value.model,
  replacement_message: draft.value.replacement_message.trim() ? draft.value.replacement_message : defaultFailureMessage,
  cadence: draft.value.cadence,
  check_every_n_messages: checkEvery.value,
  on_violation: stage.value === 'response' ? onViolation.value : 'correct',
 };
 void props.controller.create(request);
}
function updateDraft(value:GuardrailDraft){touched.model ||= draft.value.model!==value.model;touched.policy ||= draft.value.policy!==value.policy;touched.replacement ||= draft.value.replacement_message!==value.replacement_message;draft.value=value;revision.value++;}
function requestDismiss(){if(props.controller.createBusy)return;if(dirty.value){discardReturn.value=document.activeElement instanceof HTMLElement?document.activeElement:null;discardOpen.value=true;return;}void props.controller.closeCreate();}
function decideDiscard(accepted:boolean){discardOpen.value=false;if(accepted)void props.controller.closeCreate();}
defineExpose({focusHeading:()=>drawer.value?.focusHeading()});
</script>

<template>
 <CreateDrawer ref="drawer" open title="Create Guardrail" :heading-id="id+'-heading'" :form-id="id+'-form'"
  submit-label="Create guardrail" close-aria-label="Close Create Guardrail" :close-disabled="controller.createBusy"
  :submit-disabled="!valid||controller.createBusy" :initial-focus="null"
  :return-focus="controller.createReturnFocus()" @close="requestDismiss">
  <AcornStack>
   <AcornInlineAlert v-if="controller.createError" tone="critical" announcement="assertive"><div data-acorn-inline-alert-message><AcornText size="sm"><p>{{controller.createError}}</p></AcornText></div><AcornButton v-if="controller.createError.includes('load models')" variant="secondary" size="sm"><button type="button" @click="controller.loadCreateModels">Retry models</button></AcornButton></AcornInlineAlert>
   <AcornText v-if="controller.createModelsLoading" size="sm" role="status"><AcornLoadingIndicator variant="spinner" aria-hidden="true" /><p>Loading guardrail models…</p></AcornText>
   <AcornForm layout="horizontal" control-size="md" class="settings-field-layout">
    <form :id="id+'-form'" aria-label="Create Guardrail" data-acorn-settings-widths novalidate @submit.prevent="submit">
     <div class="guardrail-create-sections">
      <SettingsSection title="Guardrail details" :heading-level="3">
       <div data-acorn-settings-rows>
        <AcornInput>
         <AcornFormField label="Name (required)" :error-message="nameError">
          <input aria-label="Guardrail name (required)" maxlength="255" required :value="name" :disabled="controller.createBusy" @input="name=($event.target as HTMLInputElement).value" @blur="touched.name=true">
         </AcornFormField>
        </AcornInput>
        <AcornInput>
         <AcornFormField label="Description">
          <input aria-label="Guardrail description" maxlength="1024" :value="description" :disabled="controller.createBusy" @input="description=($event.target as HTMLInputElement).value">
         </AcornFormField>
        </AcornInput>
       </div>
      </SettingsSection>
      <SettingsSection title="When it runs" :heading-level="3">
       <div data-acorn-settings-rows>
        <AcornFormField label="Applies to">
         <AcornSelect :value="stage" @select-change-request="selectValue($event, stageOptions, value => stage = value)">
          <select data-acorn-select-control :disabled="controller.createBusy">
           <option v-for="option in stageOptions" :key="option.value" :value="option.value">{{option.label}}</option>
          </select>
         </AcornSelect>
        </AcornFormField>
        <AcornFormField label="Execution mode">
         <AcornSelect :value="executionMode" @select-change-request="selectValue($event, executionOptions, value => executionMode = value)">
          <select data-acorn-select-control :disabled="controller.createBusy">
           <option v-for="option in executionOptions" :key="option.value" :value="option.value">{{option.label}}</option>
          </select>
         </AcornSelect>
        </AcornFormField>
        <AcornFormField label="Cadence">
         <AcornSelect :value="draft.cadence" @select-change-request="selectValue($event, cadenceOptions, value => updateDraft({...draft,cadence:value}))">
          <select data-acorn-select-control :disabled="controller.createBusy">
           <option v-for="option in cadenceOptions" :key="option.value" :value="option.value">{{option.label}}</option>
          </select>
         </AcornSelect>
        </AcornFormField>
        <AcornInput>
         <AcornFormField label="Message interval (required)" :error-message="intervalError">
          <input aria-label="Message interval (required)" type="number" required min="1" max="10000" step="1" :value="checkEvery" :disabled="controller.createBusy" @input="checkEvery=Number(($event.target as HTMLInputElement).value)" @blur="touched.interval=true">
         </AcornFormField>
        </AcornInput>
       </div>
      </SettingsSection>
      <SettingsSection title="Evaluation" :heading-level="3">
       <GuardrailConfiguration :record="record" :draft="draft" :editing="true" creating
        :disabled="controller.createBusy||controller.createModelsLoading||!modelIds.length" :models="controller.createModels"
        :revision="revision" :errors="configurationErrors" @change="updateDraft">
        <template #trailing-fields>
         <AcornFormField v-if="stage==='response'" label="On violation">
          <AcornSelect :value="onViolation" @select-change-request="selectValue($event, violationOptions, value => onViolation = value)">
           <select data-acorn-select-control :disabled="controller.createBusy">
            <option v-for="option in violationOptions" :key="option.value" :value="option.value">{{option.label}}</option>
           </select>
          </AcornSelect>
         </AcornFormField>
        </template>
       </GuardrailConfiguration>
      </SettingsSection>
      <AcornText v-if="controller.createBusy" size="sm" role="status"><AcornLoadingIndicator variant="spinner" aria-hidden="true" /><p>Creating guardrail…</p></AcornText>
     </div>
    </form>
   </AcornForm>
  </AcornStack>
 </CreateDrawer>
 <Teleport to="body"><AcornConfirmationDialog :open="discardOpen" :final-focus-element="discardReturn" @confirmation-action="decideDiscard($event.detail.action==='confirm')">
  <section data-acorn-confirmation-dialog-content><header><h2 data-acorn-confirmation-dialog-title>Unsaved guardrail draft</h2></header>
   <div data-acorn-confirmation-dialog-body><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Discard this guardrail draft?</p></AcornText></div>
   <footer><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton><AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard changes</button></AcornButton></footer>
  </section>
 </AcornConfirmationDialog></Teleport>
</template>

<style scoped>
.guardrail-create-sections {
  display: grid;
  gap: var(--acorn-space-xl);
}
</style>

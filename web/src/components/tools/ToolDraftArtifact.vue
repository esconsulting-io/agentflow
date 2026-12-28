<script setup lang="ts">
import {computed,nextTick,ref,watch} from 'vue';
import {AcornBox,AcornButton,AcornForm,AcornFormField,AcornInput,AcornLoadingIndicator,AcornPanel,AcornStack,AcornSwitch,AcornTextArea} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import type {ToolDraftView} from '../../composables/useToolAuthoring';
import type {ToolDraftField} from '../../lib/tool-authoring';
import type {IntegrationReferencesView} from '../../composables/useIntegrationReferences';
import IntegrationReferencePicker from './IntegrationReferencePicker.vue';
const props=defineProps<{view:ToolDraftView;editable:boolean;canValidate:boolean;canSave:boolean;availableMessage:string;references:IntegrationReferencesView}>();
const emit=defineEmits<{change:[field:ToolDraftField,value:string|boolean];validate:[];save:[];retry:[];retryContent:[];refreshContent:[];refreshRegistration:[];finishRegistration:[];close:[origin:HTMLElement|undefined];selectIntegration:[id:string];createIntegration:[source:HTMLButtonElement];retryIntegrations:[]}>();
const heading=ref<HTMLHeadingElement|null>(null),name=ref<HTMLInputElement|null>(null),description=ref<HTMLTextAreaElement|null>(null),code=ref<HTMLTextAreaElement|null>(null),schema=ref<HTMLTextAreaElement|null>(null),tags=ref<HTMLInputElement|null>(null),group=ref<HTMLInputElement|null>(null),approval=ref<HTMLInputElement|null>(null);
const formId=computed(()=>'tool-draft-form-'+props.view.identity);
const created=computed(()=>props.view.artifact?.state.created===true||typeof props.view.artifact?.state.tool_id==='string');
const phaseText=computed(()=>props.view.phase?{'resolving-validation':'Resolving the validation agent…',validating:'Validating tool structure…','saving-content':'Saving draft content…','resolving-registration':'Resolving the registration agent…',registering:'Registering tool…','saving-state':'Recording the Created marker…',refreshing:'Checking saved state…'}[props.view.phase]:'');
const status=computed(()=>{if(phaseText.value)return phaseText.value;const notice=props.view.notice;if(props.view.proof&&!notice.includes('Structure validated'))return[notice,'Structure validated. Execution has not been tested.'].filter(Boolean).join(' ');return notice;});
let actionFocus:{element:HTMLElement;identity:number}|null=null;
function validate(event:MouseEvent){actionFocus={element:event.currentTarget as HTMLElement,identity:props.view.identity};emit('validate');}
function submit(event:SubmitEvent){if(event.submitter instanceof HTMLElement)actionFocus={element:event.submitter,identity:props.view.identity};emit('save');}
watch(()=>props.view.phase,async(phase,previous)=>{if(phase||!previous||!actionFocus)return;const target=actionFocus;actionFocus=null;await nextTick();if(props.view.identity!==target.identity||document.activeElement!==document.body)return;if(target.element.isConnected&&!target.element.matches(':disabled'))target.element.focus({preventScroll:true});else heading.value?.focus({preventScroll:true});});
function close(){emit('close',document.activeElement instanceof HTMLElement?document.activeElement:undefined);}
defineExpose({focusHeading:()=>heading.value?.focus({preventScroll:true}),focusField:(field:ToolDraftField)=>({name,description,code,schema,tags,group,approval,exportName:name}[field].value?.focus()),requestClose:close});
</script>
<template>
 <AcornPanel id="tool-draft-panel" label="Tool draft" dismiss-action="close" dismiss-label="Close tool draft" @panel-dismiss-request="close">
  <AcornHeading slot="header" size="sm"><h2 ref="heading" tabindex="-1">Tool draft</h2></AcornHeading>
  <AcornBox><AcornStack>
   <template v-if="view.load==='loading'"><AcornLoadingIndicator aria-hidden="true"/><AcornText size="sm" role="status"><p>Loading tool draft…</p></AcornText></template>
   <template v-else-if="view.load==='error'"><AcornText size="sm" role="alert"><p>{{view.loadError}}</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('retry')">Retry draft</button></AcornButton></template>
   <template v-else-if="view.form">
    <AcornText v-if="view.error" size="sm" role="alert"><p>{{view.error}}</p></AcornText>
    <AcornText v-if="availableMessage" size="sm"><p>{{availableMessage}}</p></AcornText>
    <template v-if="status"><AcornLoadingIndicator v-if="view.phase" aria-hidden="true"/><AcornText size="sm" role="status"><p>{{status}}</p></AcornText></template>
    <AcornForm layout="vertical" control-size="sm"><form :id="formId" novalidate @submit.prevent="submit"><fieldset class="integration-fields" :disabled="!editable"><legend class="sr-only">Tool draft fields</legend><AcornStack>
     <AcornInput><AcornFormField label="Name (required)" :error-message="view.fields.name??''"><input ref="name" name="name" type="text" required :aria-invalid="Boolean(view.fields.name)" :value="view.form.name" @input="emit('change','name',($event.target as HTMLInputElement).value)"/></AcornFormField></AcornInput>
     <AcornTextArea><AcornFormField label="Description (required)" :error-message="view.fields.description??''"><textarea ref="description" name="description" rows="3" required :aria-invalid="Boolean(view.fields.description)" :value="view.form.description" @input="emit('change','description',($event.target as HTMLTextAreaElement).value)"></textarea></AcornFormField></AcornTextArea>
     <AcornTextArea><AcornFormField label="JavaScript (required)" :error-message="view.fields.function_code??view.fields.export_name??''" :help-text="'Export a function named '+(view.form.name||'the tool name')+'. Schema properties must match its parameter names.'"><textarea ref="code" name="function_code" rows="10" required spellcheck="false" :aria-invalid="Boolean(view.fields.function_code||view.fields.export_name)" :value="view.form.code" @input="emit('change','code',($event.target as HTMLTextAreaElement).value)"></textarea></AcornFormField></AcornTextArea>
     <AcornTextArea><AcornFormField label="Argument schema" :error-message="view.fields.args_schema??''"><textarea ref="schema" name="args_schema" rows="6" spellcheck="false" :aria-invalid="Boolean(view.fields.args_schema)" :value="view.form.schema" @input="emit('change','schema',($event.target as HTMLTextAreaElement).value)"></textarea></AcornFormField></AcornTextArea>
     <AcornInput><AcornFormField label="Tags" help-text="Separate tags with commas or semicolons." :error-message="view.fields.tags??''"><input ref="tags" name="tags" type="text" :value="view.form.tags" @input="emit('change','tags',($event.target as HTMLInputElement).value)"/></AcornFormField></AcornInput>
     <AcornInput><AcornFormField label="Group" :error-message="view.fields.group??''"><input ref="group" name="group" type="text" :value="view.form.group" @input="emit('change','group',($event.target as HTMLInputElement).value)"/></AcornFormField></AcornInput>
     <AcornSwitch size="sm"><input :id="formId+'-approval'" ref="approval" name="require_approval" type="checkbox" role="switch" :checked="view.form.approval" @change="emit('change','approval',($event.target as HTMLInputElement).checked)"/><label :for="formId+'-approval'">Require approval</label></AcornSwitch>
    </AcornStack></fieldset></form></AcornForm>
    <AcornButton v-if="view.contentFailed&&!view.phase" variant="secondary" size="sm"><button type="button" @click="emit('retryContent')">Retry draft save</button></AcornButton>
    <AcornButton v-if="view.contentJournal&&!view.phase" variant="secondary" size="sm"><button type="button" @click="emit('refreshContent')">Check draft save</button></AcornButton>
    <template v-if="view.journal&&!view.phase"><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('refreshRegistration')">Check saved tool</button></AcornButton><AcornButton v-if="view.journal.stateRejected&&view.journal.toolId&&!view.journal.unknown" variant="primary" size="sm"><button type="button" @click="emit('finishRegistration')">Finish saving tool</button></AcornButton><AcornButton v-if="view.journal.stage==='catalog'" variant="secondary" size="sm"><button type="button" @click="emit('refreshRegistration')">Retry return to Tools</button></AcornButton></template>
    <IntegrationReferencePicker v-if="!created&&!view.journal" :view="references" @select="emit('selectIntegration',$event)" @create="emit('createIntegration',$event)" @retry="emit('retryIntegrations')"/>
   </template>
  </AcornStack></AcornBox>
  <div slot="footer" class="tool-settings-actions"><AcornButton variant="secondary" size="sm" :loading="view.phase==='validating'||view.phase==='resolving-validation'"><button type="button" :disabled="!canValidate" @click="validate">Validate</button></AcornButton><AcornButton variant="primary" size="sm" :loading="view.phase==='registering'||view.phase==='saving-state'||view.phase==='resolving-registration'"><button type="submit" :form="formId" :disabled="!canSave">Save tool</button></AcornButton></div>
 </AcornPanel>
</template>

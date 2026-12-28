<script setup lang="ts">
import{computed,nextTick,onBeforeUnmount,ref,shallowRef,watch}from'vue';
import{AcornBox,AcornButton,AcornForm,AcornFormField,AcornInlineAlert,AcornInput,AcornMarkdownEditor,AcornLoadingIndicator,AcornPanel,AcornStack,AcornTextArea}from'@es-agentflow/acorn-ui-vue';
import type{AcornMarkdownEditorRef}from'@es-agentflow/acorn-ui-vue';
import type{MarkdownEditorInputDetail}from'@es-agentflow/acorn-ui-elements';
import{AcornHeading,AcornText}from'../AcornTypography';
import{skillsAuthoringContent,skillsAuthoringForm,skillsAuthoringValidation}from'../../lib/skills-authoring';
import type{SkillsAuthoringArtifact,SkillsAuthoringContent,SkillsAuthoringForm,SkillsAuthoringHost,SkillsAuthoringOccurrence}from'../../lib/skills-authoring';
import SkillAuthoringFiles from'./SkillAuthoringFiles.vue';
import{createSkillsAuthoringActions}from'../../lib/skills-authoring-actions';
const props=defineProps<{occurrence:SkillsAuthoringOccurrence;host:SkillsAuthoringHost}>();
const emit=defineEmits<{close:[];create:[content:SkillsAuthoringContent];'draft-state':[state:{dirty:boolean;busy:boolean;unknown:boolean}]}>();
const artifact=shallowRef<SkillsAuthoringArtifact|null>(null),form=shallowRef<SkillsAuthoringForm|null>(null),state=ref<'loading'|'ready'|'error'>('loading'),dirty=ref(false),revision=ref(0),heading=ref<HTMLElement|null>(null),playbook=ref<AcornMarkdownEditorRef|null>(null);
const recoveryAction=ref<HTMLButtonElement|null>(null),createAction=ref<HTMLButtonElement|null>(null);
const actions=createSkillsAuthoringActions({host:()=>props.host,occurrence:()=>props.occurrence,artifact:()=>artifact.value,form:()=>form.value,dirty:()=>dirty.value,revision:()=>revision.value,accepted(saved,atRevision){artifact.value=saved;if(revision.value===atRevision)dirty.value=false;},reload(saved){artifact.value=saved;form.value=skillsAuthoringForm(saved.content);revision.value++;dirty.value=false;playbook.value?.element?.replaceDraft(saved.content.body);}});
const readOnly=computed(()=>actions.fieldsLocked.value||Boolean(artifact.value&&(!artifact.value.editable||artifact.value.state.created===true||typeof artifact.value.state.skill_id==='string'||artifact.value.state.discarded===true)));
const validation=computed(()=>form.value&&!readOnly.value?skillsAuthoringValidation(form.value):'');
const terminalCopy=computed(()=>artifact.value?.state.discarded===true?'Discarded':artifact.value?.state.created===true||typeof artifact.value?.state.skill_id==='string'?'Created':artifact.value&&!artifact.value.editable?'Read only':'');
const recovering = computed(() => ['create-unknown','marker-error','return-error'].includes(actions.phase.value));
const showAction = computed(() => state.value === 'ready' && (recovering.value || !terminalCopy.value && artifact.value?.editable));
let request:AbortController|null=null;
async function load(){actions.reset();request?.abort();const token=request=new AbortController(),occurrence=props.occurrence,host=props.host;state.value='loading';artifact.value=null;form.value=null;dirty.value=false;revision.value++;try{const result=await host.read(occurrence,token.signal);if(request!==token||token.signal.aborted||host!==props.host)return;artifact.value=result;form.value=skillsAuthoringForm(result.content);state.value='ready';}catch{if(request===token&&!token.signal.aborted)state.value='error';}}
function change(patch:Partial<SkillsAuthoringForm>){if(!form.value||readOnly.value)return;form.value={...form.value,...patch};revision.value++;dirty.value=true;actions.changed();}
function bodyInput(event:CustomEvent<MarkdownEditorInputDetail>){change({body:event.detail.value});}
watch(()=>[props.host.key,props.occurrence.artifactId,props.occurrence.version,props.occurrence.occurrenceId],()=>{void load();},{immediate:true});
watch([dirty,actions.phase,actions.executing,actions.unknown],()=>emit('draft-state',{dirty:dirty.value,busy:actions.blocked.value,unknown:actions.unknown.value}));
watch(actions.phase,async phase=>{
 if(!['save-error','save-unknown','create-error','create-unknown','marker-error','return-error'].includes(phase))return;
 const source=document.activeElement,owned=source===document.body||Boolean(source?.closest('acorn-panel[label="Skill draft"]'));
 await nextTick();if(!owned||actions.phase.value!==phase)return;const active=document.activeElement;
 if(active!==document.body&&active!==source)return;
 if(active===source&&source?.isConnected&&source!==document.body&&!source.matches(':disabled'))return;
 (phase==='create-error'?createAction.value:recoveryAction.value)?.focus({preventScroll:true});
});
onBeforeUnmount(()=>{request?.abort();request=null;actions.dispose();});
defineExpose({focusHeading:()=>heading.value?.focus({preventScroll:true}),get requiresLeaveGuard(){return dirty.value;},get contextBlocked(){return actions.blocked.value;},discardLocal(){actions.reset();if(artifact.value){form.value=skillsAuthoringForm(artifact.value.content);revision.value++;dirty.value=false;playbook.value?.element?.replaceDraft(artifact.value.content.body);}}});
</script>
<template><AcornPanel :body-scroll="state==='loading' ? 'content' : 'panel'" label="Skill draft" dismiss-action="close" dismiss-label="Close skill draft" @panel-dismiss-request="emit('close')">
 <AcornHeading slot="header" size="sm"><h2 ref="heading" tabindex="-1">Skill draft</h2></AcornHeading>
 <AcornBox v-if="state==='loading'" class="chat-loading-panel">
  <div class="chat-loading-status" role="status"><AcornLoadingIndicator /><AcornText size="sm"><p>Loading skill draft…</p></AcornText></div>
 </AcornBox>
 <AcornBox v-else><AcornStack>
  <template v-if="state==='error'"><AcornInlineAlert tone="critical" announcement="assertive"><div data-acorn-inline-alert-message>Couldn’t load skill draft.</div></AcornInlineAlert><AcornButton variant="secondary" size="sm"><button type="button" @click="load">Retry loading skill draft</button></AcornButton></template>
  <template v-else-if="form"><AcornInlineAlert v-if="actions.error.value || validation" :tone="actions.unknown.value?'warning':'critical'" announcement="assertive"><div data-acorn-inline-alert-message>{{actions.error.value || validation}}</div></AcornInlineAlert>
   <div v-if="actions.status.value && !(showAction && actions.executing.value)" class="chat-draft-status" role="status">
    <AcornLoadingIndicator v-if="['saving','creating','recording','returning'].includes(actions.phase.value) || actions.phase.value==='checking' && actions.executing.value" /><AcornText size="sm"><p>{{actions.status.value}}</p></AcornText>
   </div>
   <AcornText v-if="terminalCopy && terminalCopy!==actions.status.value" role="status" size="sm"><p>{{terminalCopy}}</p></AcornText>
   <AcornStack v-if="['save-error','save-unknown'].includes(actions.phase.value)" direction="inline"><AcornButton variant="secondary" size="sm"><button ref="recoveryAction" type="button" @click="actions.phase.value==='save-error'?actions.save():actions.checkDraft()">{{actions.phase.value==='save-error'?'Retry saving draft':'Check saved draft'}}</button></AcornButton><AcornButton variant="secondary" size="sm"><button type="button" @click="actions.reload()">Reload current values</button></AcornButton></AcornStack>
   <AcornForm layout="vertical"><form aria-label="Skill draft" @submit.prevent="!validation && !readOnly && actions.create()"><AcornStack>
    <AcornInput><AcornFormField label="Name (required)" help-text="Lowercase letters, numbers, and single hyphens."><input dir="ltr" aria-required="true" :value="form.name" :disabled="readOnly" @input="change({name:($event.target as HTMLInputElement).value})" /></AcornFormField></AcornInput>
    <AcornTextArea><AcornFormField label="Description (required)"><textarea aria-required="true" :value="form.description" rows="3" :disabled="readOnly" @input="change({description:($event.target as HTMLTextAreaElement).value})" /></AcornFormField></AcornTextArea>
    <AcornMarkdownEditor ref="playbook" :value="form.body" source-label="Instructions" :rows="8" :disabled="readOnly" @markdown-editor-input="bodyInput" />
    <AcornInput><AcornFormField label="Tags" help-text="Separate tags with commas or semicolons."><input dir="ltr" :value="form.tags" :disabled="readOnly" @input="change({tags:($event.target as HTMLInputElement).value})" /></AcornFormField></AcornInput>
    <AcornInput><AcornFormField label="Tools this skill needs" help-text="Separate tool names with commas or semicolons."><input dir="ltr" :value="form.requiredTools" :disabled="readOnly" @input="change({requiredTools:($event.target as HTMLInputElement).value})" /></AcornFormField></AcornInput>
    <SkillAuthoringFiles :files="form.files" :read-only="readOnly" @change="change({files:$event})" />
   </AcornStack></form></AcornForm>
  </template>
 </AcornStack></AcornBox>
 <AcornStack v-if="showAction" slot="footer" direction="inline">
  <AcornButton v-if="recovering" :loading="actions.executing.value" variant="primary" size="sm"><button ref="recoveryAction" type="button" @click="actions.finish()">{{actions.phase.value==='create-unknown'?'Check created skill':'Finish creation'}}</button></AcornButton>
  <AcornButton v-else :loading="actions.executing.value" variant="primary" size="sm"><button ref="createAction" type="button" :disabled="!actions.executing.value && (Boolean(validation)||actions.fieldsLocked.value)" @click="actions.create()">Create skill</button></AcornButton>
 </AcornStack>
</AcornPanel></template>

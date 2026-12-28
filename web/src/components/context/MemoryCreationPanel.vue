<script setup lang="ts">
import {computed,nextTick,onMounted,ref,useId,watch} from 'vue';
import {AcornBox,AcornButton,AcornConfirmationDialog,AcornForm,AcornFormField,AcornHeading,AcornSelect,AcornStack,AcornText,AcornTextArea} from '@es-agentflow/acorn-ui-vue';
import type {SelectChangeRequestDetail,SelectElement} from '@es-agentflow/acorn-ui-vue';
import type {MemoryCreationView} from '../../lib/memory-creation';
import CreateWorkspace from '../CreateWorkspace.vue';
import LoadingStatus from '../LoadingStatus.vue';
const props=defineProps<{view:MemoryCreationView;externalBusy:boolean}>(),emit=defineEmits<{close:[];edit:[field:'kind'|'content',value:string];save:[];confirm:[accepted:boolean];check:[];review:[]}>();
const workspace=ref<InstanceType<typeof CreateWorkspace>|null>(null);
const content=ref<HTMLTextAreaElement|null>(null),saveButton=ref<HTMLButtonElement|null>(null),checkButton=ref<HTMLButtonElement|null>(null),reviewButton=ref<HTMLButtonElement|null>(null),id=useId();
const readonly=computed(()=>props.view.phase!=='editing'||props.externalBusy),count=computed(()=>Array.from(props.view.draft.content).length);
function kind(event:CustomEvent<SelectChangeRequestDetail>){const value=event.detail.value;if(readonly.value||value!=='core'&&value!=='archival')return;(event.currentTarget as SelectElement).value=value;emit('edit','kind',value);}
watch(()=>props.view.fieldError,async error=>{if(error){await nextTick();if(document.activeElement===saveButton.value||document.activeElement===document.body)content.value?.focus({preventScroll:true});}});
watch(()=>props.view.phase,async(phase,previous)=>{if((previous==='saving'||previous==='checking')&&['editing','uncertain'].includes(phase)){await nextTick();if(document.activeElement===document.body||document.activeElement===saveButton.value||document.activeElement===checkButton.value)(phase==='editing'?saveButton.value:props.view.receipt?checkButton.value:reviewButton.value)?.focus({preventScroll:true});}},{flush:'post'});
onMounted(()=>workspace.value?.focusHeading());
</script>
<template>
 <CreateWorkspace ref="workspace" as="section" title="New memory" :heading-id="`${id}-heading`"
  dismiss-label="Close new memory" @close="$emit('close')">
  <AcornStack>
   <AcornText size="sm" tone="secondary"><p>Manual memories are saved for you in the current workspace scope.</p></AcornText>
   <LoadingStatus v-if="view.phase==='saving'||view.phase==='checking'" :message="view.phase==='saving'?'Saving memory…':'Checking the returned memory…'" />
   <AcornText v-if="view.message" role="alert"><p>{{view.message}}</p></AcornText>
   <AcornForm layout="vertical"><form :id="id" novalidate @submit.prevent="$emit('save')"><AcornStack>
    <AcornFormField label="Memory kind" layout="vertical"><AcornSelect :value="view.draft.kind" controlled @select-change-request="kind"><select data-acorn-select-control :disabled="readonly"><option value="core">Core</option><option value="archival">Archival</option></select></AcornSelect></AcornFormField>
    <AcornTextArea><AcornFormField label="Content (required)" layout="vertical"><textarea ref="content" :value="view.draft.content" rows="8" required :readonly="readonly" :aria-invalid="Boolean(view.fieldError)" :aria-describedby="`${id}-count${view.fieldError?' '+id+'-error':''}`" @input="$emit('edit','content',($event.target as HTMLTextAreaElement).value)" /></AcornFormField></AcornTextArea>
    <AcornText size="sm" tone="secondary"><p :id="`${id}-count`">{{count}} / 4,000 characters</p></AcornText><AcornText v-if="view.fieldError" role="alert"><p :id="`${id}-error`">{{view.fieldError}}</p></AcornText>
    <AcornText v-if="view.draft.kind==='archival'" size="sm" tone="secondary"><p>Archival memories use the workspace embedding provider and may incur usage.</p></AcornText>
   </AcornStack></form></AcornForm>
   <AcornButton v-if="view.receipt&&(view.phase==='uncertain'||view.phase==='checking')" variant="secondary"><button ref="checkButton" type="button" :disabled="view.phase==='checking'" @click="$emit('check')">Check created memory</button></AcornButton>
   <AcornButton v-if="view.phase==='uncertain'" variant="secondary"><button ref="reviewButton" type="button" @click="$emit('review')">Review saved memories</button></AcornButton>
  </AcornStack>
  <template #actions><div slot="footer">
    <AcornButton variant="primary" size="sm"><button ref="saveButton" type="submit" :form="id" :disabled="readonly">Save memory</button></AcornButton>
  </div></template>
 </CreateWorkspace>
 <Teleport to="body"><AcornConfirmationDialog :open="view.phase==='confirming'" @confirmation-action="$emit('confirm',$event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Save archival memory</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornStack><AcornText><p data-acorn-confirmation-dialog-message>Saving this archival memory sends its content to the workspace embedding provider and may incur usage.</p></AcornText><AcornText><p class="memory-draft-content">{{view.draft.content}}</p></AcornText></AcornStack></AcornBox></div><footer><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton><AcornButton variant="primary"><button type="button" data-acorn-confirmation-dialog-confirm>Save archival memory</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
</template>
<style scoped>.memory-draft-content{white-space:pre-wrap;overflow-wrap:anywhere}</style>

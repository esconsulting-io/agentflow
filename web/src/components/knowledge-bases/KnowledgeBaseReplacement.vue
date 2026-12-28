<script setup lang="ts">
import {computed,nextTick,onBeforeUnmount,ref,shallowRef,useId,watch} from 'vue';
import {AcornBox,AcornButton,AcornConfirmationDialog,AcornFileUpload,AcornForm,AcornFormField,AcornSelect,AcornStack} from '@es-agentflow/acorn-ui-vue';
import type {FileUploadActionDetail,FileUploadItem,FileUploadSelectDetail,SelectChangeRequestDetail,SelectElement} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import LoadingStatus from '../LoadingStatus.vue';
import {KbAvailabilitySessionError} from '../../lib/kb-availability';
import {kbReplacementNeedsReview,type KbReplacementActivity} from '../../lib/kb-replacement-activity';
import type {KbReplacementRepository,KbReplacementSnapshot} from '../../lib/kb-replacement';
import {knowledgeBaseFileAccept} from '../../lib/knowledge-base-create';
const props=defineProps<{id:string;repository:KbReplacementRepository;activity:KbReplacementActivity;contextKey:string;targetLabel:string;busy:boolean}>();
const emit=defineEmits<{refresh:[]}>();
const uid=useId(),snapshot=shallowRef<KbReplacementSnapshot|null>(null),phase=ref<'loading'|'ready'|'error'>('loading'),heading=ref<HTMLElement|null>(null),selectedId=ref<string|null>(null),file=shallowRef<File|null>(null),fileKey=ref(0),error=ref<string|null>(null),returnFocus=shallowRef<HTMLElement|null>(null),selection=shallowRef<{before:KbReplacementSnapshot;source:NonNullable<KbReplacementSnapshot['inventory']>['sources'][number];file:File;repository:KbReplacementRepository;contextKey:string}|null>(null);let alive=true,request:AbortController|null=null;
const entry=computed(()=>props.activity.entries.value.find(entry=>entry.contextKey===props.contextKey&&entry.kbId===props.id));
const sources=computed(()=>snapshot.value?.inventory?.sources.filter(source=>['indexed','empty','failed'].includes(source.state))??[]),source=computed(()=>sources.value.find(source=>source.document_id===selectedId.value)??null);
const blocked=computed(()=>phase.value!=='ready'||!snapshot.value?.canReplace||props.busy||props.activity.blocked(props.contextKey,props.id));
const items=computed<readonly FileUploadItem[]>(()=>file.value?[{id:'replacement',file:file.value,status:'selected',actions:['remove']}]:[]);
const alerted=computed(()=>Boolean(entry.value&&(['uncertain','rejected','forbidden','conflict'].includes(entry.value.phase)||['unverified','failed','cancelled'].includes(entry.value.verification?.phase??''))));
function clearFile(){file.value=null;fileKey.value++;}
async function load(checkActivity=true){
 if(!alive||props.activity.retired.value)return;request?.abort();const current=request=new AbortController(),repository=props.repository,id=props.id,previous=source.value;phase.value='loading';error.value=null;
 try{if(checkActivity&&entry.value&&!['sending','resolved'].includes(entry.value.phase))await props.activity.check(entry.value.key,repository,props.contextKey);if(!alive||current!==request||current.signal.aborted||props.activity.retired.value)return;const value=entry.value?.current??await repository.read(id,current.signal);if(!alive||current!==request||current.signal.aborted)return;if(!props.activity.observe(value.detail.owner)){snapshot.value=null;return;}snapshot.value=value;if(previous&&JSON.stringify(previous)!==JSON.stringify(value.inventory?.sources.find(source=>source.document_id===previous.document_id))){selectedId.value=null;clearFile();}phase.value='ready';}
 catch(cause){if(!alive||current!==request||current.signal.aborted)return;if(cause instanceof KbAvailabilitySessionError){props.activity.retire();snapshot.value=null;return;}phase.value='error';}
 finally{if(request===current)request=null;}
}
function chooseSource(event:CustomEvent<SelectChangeRequestDetail>){if(blocked.value)return;const value=event.detail.value;if(value!==null&&value!==''&&!sources.value.some(source=>source.document_id===value))return;(event.currentTarget as SelectElement).value=value;selectedId.value=value||null;clearFile();error.value=null;}
function chooseFile(event:CustomEvent<FileUploadSelectDetail>){if(blocked.value)return;if(event.detail.files.length!==1){clearFile();error.value='Choose exactly one replacement file.';return;}file.value=event.detail.files[0]??null;error.value=null;}
function fileAction(event:CustomEvent<FileUploadActionDetail>){if(!blocked.value&&event.detail.action==='remove')file.value=null;}
function ask(event:SubmitEvent){if(blocked.value||!snapshot.value||!source.value||!file.value)return;returnFocus.value=event.submitter instanceof HTMLElement?event.submitter:heading.value;selection.value={before:structuredClone(snapshot.value),source:structuredClone(source.value),file:file.value,repository:props.repository,contextKey:props.contextKey};}
async function decide(confirm:boolean){const captured=selection.value;if(confirm)returnFocus.value=heading.value;selection.value=null;if(!confirm||!captured||!alive||captured.repository!==props.repository||captured.contextKey!==props.contextKey)return;if(props.busy||props.activity.blocked(props.contextKey,props.id)){error.value='Another source operation needs completion or review.';return;}clearFile();await props.activity.run(props.contextKey,props.targetLabel,props.repository,captured.before,captured.source,captured.file);if(alive&&captured.repository===props.repository)await load(false);}
async function restoreReadFocus(){await nextTick();if(alive&&document.activeElement===document.body)heading.value?.focus({preventScroll:true});}
async function refresh(){await load();await restoreReadFocus();}
async function check(){if(entry.value)await props.activity.check(entry.value.key,props.repository,props.contextKey);if(alive){await load(false);await restoreReadFocus();}}
async function adopt(){if(entry.value)await props.activity.adopt(entry.value.key,props.repository,props.contextKey);if(alive){selectedId.value=null;clearFile();await load(false);await nextTick();if(document.activeElement===document.body)heading.value?.focus({preventScroll:true});}}
const optionLabel=(row:typeof sources.value[number])=>`${row.original_filename??'Unnamed original'} · ${row.size_bytes===null?'Size unavailable':`${row.size_bytes} bytes`} · ${row.state}${sources.value.filter(other=>other.original_filename===row.original_filename).length>1?` · ${row.document_id}`:''}`;
watch(()=>props.activity.retired.value,ended=>{if(ended){request?.abort();snapshot.value=null;selection.value=null;selectedId.value=null;file.value=null;returnFocus.value=null;}},{flush:'sync'});
watch(()=>entry.value?.verification?.phase,(phase,previous)=>{if(alive&&phase!==previous&&(phase==='completed'||phase==='empty'))emit('refresh');});
watch([()=>props.repository,()=>props.id,()=>props.contextKey],()=>{snapshot.value=null;selection.value=null;selectedId.value=null;clearFile();void load();},{immediate:true});
onBeforeUnmount(()=>{alive=false;request?.abort();snapshot.value=null;selection.value=null;file.value=null;returnFocus.value=null;});
</script>
<template>
 <section aria-label="Replace an original file"><AcornStack>
  <AcornHeading size="sm"><h3 ref="heading" tabindex="-1">Replace an original file</h3></AcornHeading>
  <AcornText size="sm"><p>Replace one retained original. Its existing content stays in use until a readable replacement is indexed. An empty extraction keeps the original.</p></AcornText>
  <LoadingStatus v-if="phase==='loading'" message="Loading current sources and authority…" /><AcornText v-else-if="phase==='error'" role="alert"><p>Couldn’t verify current sources and authority. Refresh sources to try again.</p></AcornText>
  <AcornText v-if="snapshot?.reason" size="sm"><p>{{snapshot.reason}}</p></AcornText><AcornText v-if="snapshot?.inventory" size="sm"><p>{{snapshot.inventory.total_count}} visible {{snapshot.inventory.total_count===1?'original':'originals'}} retained.</p></AcornText>
  <AcornText v-if="entry" :role="alerted?'alert':'status'"><p>{{entry.message}}</p></AcornText><AcornText v-if="entry?.readbackError" role="alert"><p>{{entry.readbackError}}</p></AcornText>
  <AcornForm v-if="snapshot?.canReplace" layout="vertical" control-size="sm"><form aria-label="Replace retained original" @submit.prevent="ask"><AcornStack>
   <AcornFormField label="Original file"><AcornSelect controlled :value="selectedId" @select-change-request="chooseSource"><select data-acorn-select-control :disabled="blocked"><option value="">Choose an original file</option><option v-for="row in sources" :key="row.document_id" :value="row.document_id">{{optionLabel(row)}}</option></select></AcornSelect></AcornFormField>
   <AcornFileUpload :key="fileKey" :items="items" variant="area" presentation="list" :label="file?'Choose a different replacement file':'Choose a replacement file'" description="Drop a file here. The replacement uploads after you confirm." @file-upload-select-request="chooseFile" @file-upload-action-request="fileAction">
    <input :id="uid+'-file'" type="file" name="replacementFile" data-acorn-file-upload-input aria-label="Replacement file" :accept="knowledgeBaseFileAccept" :disabled="blocked">
   </AcornFileUpload>
   <AcornText v-if="error" role="alert"><p>{{error}}</p></AcornText><AcornButton variant="primary" size="sm"><button type="submit" :disabled="blocked||!source||!file">Replace file</button></AcornButton>
  </AcornStack></form></AcornForm>
  <div class="kb-replacement-actions"><AcornButton variant="secondary" size="sm"><button type="button" :disabled="phase==='loading'||entry?.phase==='sending'||entry?.checking" @click="refresh">Refresh sources</button></AcornButton><AcornButton v-if="entry&&!['sending','resolved'].includes(entry.phase)" variant="secondary" size="sm" :loading="entry.checking"><button type="button" :disabled="entry.checking" @click="check">Check replacement</button></AcornButton><AcornButton v-if="entry?.current&&kbReplacementNeedsReview(entry)" variant="secondary" size="sm"><button type="button" :disabled="entry.checking" @click="adopt">Use current sources</button></AcornButton></div>
 </AcornStack></section>
 <Teleport to="body"><AcornConfirmationDialog :open="selection!==null" :final-focus-element="returnFocus" @confirmation-action="decide($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Replace original file</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText><p data-acorn-confirmation-dialog-message>{{selection?`Replace ${selection.source.original_filename??'the selected original'} with ${selection.file.name} (${selection.file.size} bytes) in ${targetLabel}? The original remains until a readable replacement is published; empty extraction keeps it.`:'Review this file replacement.'}}</p></AcornText></AcornBox></div><footer class="kb-replacement-actions"><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>Keep original file</button></AcornButton><AcornButton variant="primary"><button type="button" data-acorn-confirmation-dialog-confirm>Replace file</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
</template>
<style scoped>.kb-replacement-actions { display:flex; flex-wrap:wrap; gap:var(--acorn-space-sm); }</style>

<script setup lang="ts">
import {computed,nextTick,onBeforeUnmount,ref,shallowRef,watch} from 'vue';
import {AcornBox,AcornButton,AcornConfirmationDialog,AcornStack} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import LoadingStatus from '../LoadingStatus.vue';
import {KbAvailabilitySessionError} from '../../lib/kb-availability';
import type {KbIndexRepository,KbIndexSnapshot} from '../../lib/kb-index-recovery';
import {kbIndexNeedsReview,type KbIndexActivity} from '../../lib/kb-index-activity';
import type {KnowledgeBaseSearch,KnowledgeBaseSearchOptions} from '../../lib/knowledge-base-search';
const props=defineProps<{id:string;repository:KbIndexRepository;activity:KbIndexActivity;contextKey:string;targetLabel:string;busy:boolean;search:KnowledgeBaseSearch}>();
const emit=defineEmits<{rerun:[options:KnowledgeBaseSearchOptions,source:HTMLButtonElement|null]}>();
const record=shallowRef<KbIndexSnapshot|null>(null),phase=ref<'loading'|'ready'|'error'>('loading'),heading=ref<HTMLElement|null>(null),returnFocus=shallowRef<HTMLElement|null>(null),selection=shallowRef<{before:KbIndexSnapshot;repository:KbIndexRepository;contextKey:string}|null>(null),notice=ref<string|null>(null);let alive=true,request:AbortController|null=null;
const rerunRequest=shallowRef<AbortController|null>(null);
const rerunning=computed(()=>rerunRequest.value!==null);
function cancelRerun(){
 rerunRequest.value?.abort();
 rerunRequest.value=null;
}
const entry=computed(()=>props.activity.entries.value.find(entry=>entry.contextKey===props.contextKey&&entry.before.detail.id===props.id));
const label=computed(()=>(selection.value?.before.operation??record.value?.operation)==='refresh'?'Refresh website index':'Rebuild file index');
const canQuery=computed(()=>phase.value==='ready'&&record.value?.canQuery&&!props.busy&&!props.activity.blocked(props.contextKey,props.id)&&!rerunning.value&&props.search.phase.value!=='loading'&&Boolean(props.search.query.value.trim()));
async function focus(){await nextTick();if(alive&&document.activeElement===document.body)heading.value?.focus({preventScroll:true});}
async function load(){
 if(!alive||props.activity.retired.value||rerunning.value)return;request?.abort();const current=request=new AbortController(),repository=props.repository,id=props.id;phase.value='loading';notice.value=null;
 try{const value=await repository.read(id,current.signal);if(!alive||current!==request||current.signal.aborted)return;if(!props.activity.observe(value.detail.owner)){record.value=null;return;}record.value=value;if(entry.value&&entry.value.phase!=='sending'&&entry.value.phase!=='resolved')await props.activity.check(entry.value.key,repository,props.contextKey);if(!alive||current!==request||current.signal.aborted)return;phase.value='ready';}
 catch(error){if(!alive||current!==request||current.signal.aborted)return;if(error instanceof KbAvailabilitySessionError){props.activity.retire();record.value=null;return;}phase.value='error';}
 finally{if(request===current)request=null;}
 await focus();
}
function ask(event:Event){if(!record.value?.canStart||phase.value!=='ready'||props.busy||props.activity.blocked(props.contextKey,props.id))return;returnFocus.value=event.currentTarget instanceof HTMLElement?event.currentTarget:heading.value;selection.value={before:structuredClone(record.value),repository:props.repository,contextKey:props.contextKey};}
async function decide(confirm:boolean){const captured=selection.value;if(confirm)returnFocus.value=heading.value;selection.value=null;if(!confirm||!captured||!alive||props.busy||captured.repository!==props.repository||captured.contextKey!==props.contextKey)return;notice.value=null;await props.activity.run(props.contextKey,props.targetLabel,props.repository,captured.before);await focus();}
async function check(adopt=false){if(!entry.value)return;if(adopt)await props.activity.adopt(entry.value.key,props.repository,props.contextKey);else await props.activity.check(entry.value.key,props.repository,props.contextKey);await focus();}
async function rerun(event:Event){
 if(!canQuery.value||!record.value)return;
 const source=event.currentTarget instanceof HTMLButtonElement?event.currentTarget:null;
 const before=structuredClone(record.value),repository=props.repository,id=props.id,contextKey=props.contextKey;
 const query=props.search.query.value,options={...props.search.options.value};
 const current=rerunRequest.value=new AbortController();
 notice.value=null;
 try{
  const value=await repository.read(id,current.signal);
  if(current!==rerunRequest.value||repository!==props.repository||contextKey!==props.contextKey||id!==props.id)return;
  if(!props.activity.observe(value.detail.owner))return;
  record.value=value;
  if(props.busy||props.activity.blocked(contextKey,id)||props.search.phase.value==='loading'||query!==props.search.query.value||JSON.stringify(options)!==JSON.stringify(props.search.options.value)||JSON.stringify(value)!==JSON.stringify(before)||!value.canQuery){
   notice.value='Query, settings, authority or index readiness changed. Review the current state before running retrieval.';
   return;
  }
  emit('rerun',options,source);
  notice.value='Retrieval requested for the current query. See Search preview for the result.';
 }catch(error){
  if(current!==rerunRequest.value)return;
  if(error instanceof KbAvailabilitySessionError){props.activity.retire();return;}
  notice.value='Couldn’t verify current readiness. No retrieval was run.';
 }finally{
  if(current===rerunRequest.value)rerunRequest.value=null;
 }
 await focus();
}
watch(()=>entry.value?.current,value=>{if(value)record.value=value;});
watch(()=>props.search.cancelRevision.value,cancelRerun,{flush:'sync'});
watch(()=>props.activity.retired.value,ended=>{if(ended){request?.abort();cancelRerun();record.value=null;selection.value=null;returnFocus.value=null;notice.value=null;}},{flush:'sync'});
watch([()=>props.repository,()=>props.id,()=>props.contextKey],()=>{cancelRerun();record.value=null;selection.value=null;void load();},{immediate:true});
onBeforeUnmount(()=>{alive=false;request?.abort();cancelRerun();selection.value=null;returnFocus.value=null;});
</script>
<template><section aria-label="Index recovery"><AcornStack>
 <AcornHeading size="sm"><h3 ref="heading" tabindex="-1">Index readiness</h3></AcornHeading>
 <AcornText size="sm"><p>Check saved settings separately from retrieval results. Rebuilding can use paid embedding or extraction providers. No retrieval is rerun automatically.</p></AcornText>
 <AcornText v-if="activity.retired.value"><p>Reopen the workspace to load index readiness.</p></AcornText><LoadingStatus v-else-if="phase==='loading'" message="Loading current index readiness…" /><AcornText v-else-if="phase==='error'" role="alert"><p>Couldn’t verify current index readiness and authority. No index request was sent again.</p></AcornText>
 <template v-if="record&&!activity.retired.value"><AcornText size="sm"><p>{{record.requiresReindex||record.requiresRefresh?'Last checked settings require an index rebuild. Existing retrieval can use prior content.':record.indexState==='empty'?'Last checked index has no indexed content.':'Last checked settings do not require an index rebuild.'}} {{(record.requiresReindex||record.requiresRefresh||record.processing)?record.reason??'':''}}</p></AcornText><AcornText v-if="entry" :role="['uncertain','conflict','forbidden','rejected'].includes(entry.phase)?'alert':'status'"><p>{{entry.message}}</p></AcornText><AcornText v-if="entry?.readbackError" role="alert"><p>{{entry.readbackError}}</p></AcornText></template>
 <AcornText v-if="notice" role="status"><p>{{notice}}</p></AcornText>
 <div v-if="!activity.retired.value" class="kb-index-actions"><AcornButton variant="secondary" size="sm"><button type="button" :disabled="phase==='loading'||entry?.phase==='sending'||entry?.checking||rerunning" @click="load">Refresh index readiness</button></AcornButton><AcornButton v-if="record?.canStart" variant="secondary" size="sm"><button type="button" :disabled="phase!=='ready'||busy||activity.blocked(contextKey,id)||rerunning" @click="ask">{{label}}</button></AcornButton><AcornButton v-if="entry&&entry.phase!=='sending'" variant="secondary" size="sm" :loading="entry.checking"><button type="button" :disabled="entry.checking||rerunning" @click="check()">{{entry.receipt?'Check index job':'Check current readiness'}}</button></AcornButton><AcornButton v-if="entry?.current&&kbIndexNeedsReview(entry)" variant="secondary" size="sm"><button type="button" :disabled="entry.checking||rerunning" @click="check(true)">Use current readiness</button></AcornButton><AcornButton variant="secondary" size="sm" :loading="rerunning"><button type="button" :disabled="!canQuery" @click="rerun">Run current query</button></AcornButton></div>
</AcornStack></section>
<Teleport to="body"><AcornConfirmationDialog :open="selection!==null" :final-focus-element="returnFocus" @confirmation-action="decide($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>{{label}}</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText><p data-acorn-confirmation-dialog-message>{{selection?`${label} for ${selection.before.detail.name} in ${targetLabel}? This can use paid providers to process the current sources and saved settings. The service may return an existing job. Retrieval will wait for a separate explicit action.`:'Review this index action.'}}</p></AcornText></AcornBox></div><footer class="kb-index-actions"><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>Keep current index</button></AcornButton><AcornButton variant="primary"><button type="button" data-acorn-confirmation-dialog-confirm>{{label}}</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport></template>
<style scoped>.kb-index-actions{display:flex;flex-wrap:wrap;gap:var(--acorn-space-sm)}</style>
